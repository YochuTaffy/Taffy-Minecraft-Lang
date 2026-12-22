"""Offline Modrinth resolver tests using mocked HTTP responses only."""

from __future__ import annotations

import hashlib
import io
import json
import re
import threading
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from gui.cli_mapping import build_cli_arguments
from src.jar_scanner import scan_paths, scan_jar
from src.modid_resolver import (
    DEFAULT_DOWNLOAD_ROOT,
    UNABLE_TO_CONFIRM_MESSAGE,
    ModrinthResolver,
    resolve_all_modids,
    search_match_score,
)


def _write_jar(path: Path, files: dict[str, str | bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            if isinstance(content, bytes):
                archive.writestr(name, content)
            else:
                archive.writestr(name, content)
    return path


def _user_jar(
    path: Path,
    *,
    name: str = "Test Mod",
    version: str = "1.0.0",
    author: str = "Tester",
    asset: str = "mystery",
) -> Path:
    return _write_jar(
        path,
        {
            "META-INF/mods.toml": (
                'modLoader="javafml"\n'
                "[[mods]]\n"
                f'displayName="{name}"\n'
                f'version="{version}"\n'
                f'authors="{author}"\n'
            ),
            f"assets/{asset}/lang/en_us.json": json.dumps({"a": "A"}),
        },
    )


def _candidate_jar(
    path: Path,
    *,
    modid: str = "testmod",
    name: str = "Test Mod",
    version: str = "1.0.0",
    author: str = "Tester",
    asset: str = "testmod",
) -> tuple[Path, bytes]:
    path = _write_jar(
        path,
        {
            "META-INF/mods.toml": (
                'modLoader="javafml"\n'
                "[[mods]]\n"
                f'modId="{modid}"\n'
                f'displayName="{name}"\n'
                f'version="{version}"\n'
                f'authors="{author}"\n'
            ),
            f"assets/{asset}/lang/en_us.json": json.dumps({"a": "A"}),
        },
    )
    return path, path.read_bytes()


def _candidate_bytes(
    *,
    modid: str = "testmod",
    name: str = "Test Mod",
    version: str = "1.0.0",
    author: str = "Tester",
    asset: str = "testmod",
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "META-INF/mods.toml",
            (
                'modLoader="javafml"\n'
                "[[mods]]\n"
                f'modId="{modid}"\n'
                f'displayName="{name}"\n'
                f'version="{version}"\n'
                f'authors="{author}"\n'
            ),
        )
        archive.writestr(
            f"assets/{asset}/lang/en_us.json",
            json.dumps({"a": "A"}),
        )
    return buffer.getvalue()


class Clock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeModrinth:
    """Tiny in-memory Modrinth search/version/download server."""

    def __init__(self) -> None:
        self.hits: list[dict[str, Any]] = []
        self.versions: dict[str, list[dict[str, Any]]] = {}
        self.downloads: dict[str, bytes] = {}
        self.requests: list[str] = []
        self.headers: list[dict[str, str]] = []
        self.search_override: list[httpx.Response] = []
        self.version_override: list[httpx.Response] = []
        self.download_override: list[httpx.Response] = []
        self.download_count: dict[str, int] = {}
        self.max_active = 0
        self.active = 0

    def add_project(
        self,
        *,
        project_id: str,
        slug: str,
        title: str,
        loader: str = "forge",
        game_version: str = "1.20.1",
        version_number: str = "1.0.0",
        filename: str = "testmod-1.0.0.jar",
        content: bytes = b"",
        modid: str = "testmod",
        display_name: str | None = None,
        hash_override: dict[str, str] | None = None,
    ) -> None:
        content = content or _candidate_bytes(
            modid=modid,
            name=display_name or title,
            version=version_number,
        )
        self.hits.append(
            {
                "project_id": project_id,
                "slug": slug,
                "title": title,
                "description": f"{title} description",
                "loaders": [loader],
                "game_versions": [game_version],
            }
        )
        url = f"https://cdn.example.test/{project_id}/{filename}"
        hashes = hash_override or {
            "sha1": hashlib.sha1(content).hexdigest(),
            "sha512": hashlib.sha512(content).hexdigest(),
        }
        self.versions[project_id] = [
            {
                "id": f"version-{project_id}",
                "project_id": project_id,
                "version_number": version_number,
                "name": version_number,
                "loaders": [loader],
                "game_versions": [game_version],
                "files": [
                    {
                        "url": url,
                        "filename": filename,
                        "primary": True,
                        "size": len(content),
                        "hashes": hashes,
                    }
                ],
            }
        ]
        self.downloads[url] = content

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            self.requests.append(str(request.url))
            self.headers.append(dict(request.headers))
            path = request.url.path
            if path.endswith("/search"):
                if self.search_override:
                    return self.search_override.pop(0)
                return httpx.Response(200, json={"hits": list(self.hits)})
            match = re.search(r"/project/([^/]+)/version$", path)
            if match:
                if self.version_override:
                    return self.version_override.pop(0)
                project_id = match.group(1)
                return httpx.Response(200, json=self.versions.get(project_id, []))
            url = str(request.url)
            if url in self.downloads:
                if self.download_override:
                    return self.download_override.pop(0)
                self.download_count[url] = self.download_count.get(url, 0) + 1
                return httpx.Response(200, content=self.downloads[url])
            return httpx.Response(404, json={"error": "not found"})
        finally:
            self.active -= 1


def _resolve(
    server: FakeModrinth,
    jars: list[Path],
    tmp_path: Path,
    *,
    keep: bool = False,
    clock: Clock | None = None,
    cancel_event: threading.Event | None = None,
    download_dir: Path | None = None,
    selection_path: Path | None = None,
    max_retries: int = 2,
    backoff_base: float = 0.01,
    mc_version: str = "1.20.1",
):
    clock = clock or Clock()
    download_dir = download_dir or (tmp_path / "downloads" / "job-test")
    transport = httpx.MockTransport(server)
    return resolve_all_modids(
        jars,
        mc_version=mc_version,
        keep_downloads=keep,
        download_dir=download_dir,
        selection_path=selection_path,
        transport=transport,
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
        cancel_event=cancel_event,
        max_retries=max_retries,
        backoff_base=backoff_base,
        log_fn=lambda message: None,
    )


def test_modrinth_download_hash_parse_and_real_modid_auto_adoption(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(
        project_id="proj123",
        slug="project-slug-not-modid",
        title="Test Mod",
        modid="real_mod",
    )
    outcomes, status = _resolve(server, [jar], tmp_path)
    outcome = outcomes[jar.as_posix()]
    assert status.errors == []
    assert status.needs_confirmation is False
    assert outcome.modid == "real_mod"  # parsed metadata, not slug/project_id
    assert outcome.source == "modrinth_download"
    assert outcome.confidence == 0.95
    assert outcome.search_query is not None
    assert "Test Mod" in outcome.search_query
    assert outcome.search_results == [
        {
            "project_id": "proj123",
            "slug": "project-slug-not-modid",
            "title": "Test Mod",
            "description": "Test Mod description",
            "loaders": ["forge"],
            "game_versions": ["1.20.1"],
            "downloaded_modid": "real_mod",
            "match_score": 1.0,
        }
    ]
    assert len(outcome.candidates) == 1
    candidate = outcome.candidates[0]
    assert candidate["modid"] == "real_mod"
    assert candidate["source"] == "modrinth_download"
    assert candidate["confidence"] == 0.95
    assert candidate["selected"] is True
    assert candidate["project_id"] == "proj123"
    assert candidate["slug"] == "project-slug-not-modid"
    assert candidate["match_score"] == 1.0
    assert candidate["loaders"] == ["forge"]
    assert candidate["game_versions"] == ["1.20.1"]
    assert candidate["file_version"] == "1.0.0"
    assert candidate["project_url"] == "https://modrinth.com/mod/project-slug-not-modid"
    assert outcome.download_path is None
    # Default retention is off: downloaded temp file was deleted.
    assert not list((tmp_path / "downloads").rglob("*.jar"))
    # Every request carries the explicit User-Agent.
    assert server.headers
    assert all(headers.get("user-agent") == "mc-lang-packer/1.0" for headers in server.headers)


def test_modrinth_download_is_not_added_to_scan_or_language_queue(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(
        project_id="proj123",
        slug="test-mod",
        title="Test Mod",
        modid="testmod",
    )
    download_dir = tmp_path / "downloads" / "job-scan"
    status: dict[str, Any] = {}
    report = scan_paths(
        [jar],
        max_depth=0,
        auto_modid=True,
        mc_version="1.20.1",
        keep_modid_downloads=True,
        download_dir=download_dir,
        modrinth_transport=httpx.MockTransport(server),
        sleep_fn=lambda seconds: None,
        log_fn=lambda message: None,
        resolution_status=status,
    )
    assert len(report["jars"]) == 1
    record = report["jars"][0]
    assert record["path"] == jar.as_posix()
    assert record["modid"] == "testmod"
    assert record["modid_source"] == "modrinth_download"
    assert record["modid_confidence"] == 0.95
    assert record["modid_search_query"]
    assert record["modid_search_results"][0]["downloaded_modid"] == "testmod"
    assert record["modid_download_path"]
    retained = Path(record["modid_download_path"])
    assert retained.is_file() and retained.read_bytes()
    assert retained.is_relative_to(download_dir)
    assert [item["path"] for item in report["language_files"]] == [
        "assets/mystery/lang/en_us.json"
    ]
    assert all(item["jar"] == jar.as_posix() for item in report["language_files"])
    assert all(item["modid"] == "testmod" for item in report["language_files"])
    assert status["needs_confirmation"] is False


def test_keep_downloads_only_survives_success_and_default_deletes(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(project_id="p1", slug="test-mod", title="Test Mod", modid="testmod")
    download_dir = tmp_path / "downloads" / "keep-job"
    outcomes, status = _resolve(
        server, [jar], tmp_path, keep=True, download_dir=download_dir
    )
    outcome = outcomes[jar.as_posix()]
    assert outcome.download_path is not None
    kept = Path(outcome.download_path)
    assert kept.is_file()
    assert kept.is_relative_to(download_dir)
    assert zipfile.is_zipfile(kept)

    server2 = FakeModrinth()
    server2.add_project(project_id="p1", slug="test-mod", title="Test Mod", modid="testmod")
    delete_dir = tmp_path / "downloads" / "delete-job"
    outcomes2, _ = _resolve(
        server2, [jar], tmp_path, keep=False, download_dir=delete_dir
    )
    assert outcomes2[jar.as_posix()].download_path is None
    assert not any(path.is_file() for path in delete_dir.rglob("*"))


def test_hash_mismatch_retries_then_succeeds_or_fails_without_using_file(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(project_id="p1", slug="test-mod", title="Test Mod", modid="testmod")
    # Queue one bad download response, then allow the valid one.
    good_url = next(iter(server.downloads))
    server.download_override = [httpx.Response(200, content=b"corrupted bytes")]
    clock = Clock()
    outcomes, status = _resolve(server, [jar], tmp_path, clock=clock, keep=True)
    outcome = outcomes[jar.as_posix()]
    assert outcome.modid == "testmod"
    assert server.download_count.get(good_url) == 1
    assert clock.sleeps  # mismatch was retried with backoff
    assert outcome.download_path and Path(outcome.download_path).is_file()

    # All hash attempts fail: no parsed/used modId, no retained file.
    server_bad = FakeModrinth()
    server_bad.add_project(
        project_id="p1",
        slug="test-mod",
        title="Test Mod",
        modid="testmod",
        hash_override={"sha1": "0" * 40, "sha512": "0" * 128},
    )
    bad_dir = tmp_path / "downloads" / "bad-hash-job"
    clock2 = Clock()
    outcomes_bad, status_bad = _resolve(
        server_bad,
        [jar],
        tmp_path,
        keep=True,
        clock=clock2,
        download_dir=bad_dir,
        max_retries=1,
    )
    bad_outcome = outcomes_bad[jar.as_posix()]
    assert bad_outcome.modid is None
    assert bad_outcome.source == "none"
    assert bad_outcome.confidence == 0.0
    assert bad_outcome.download_path is None
    assert status_bad.errors
    assert not any(path.is_file() for path in bad_dir.rglob("*"))
    assert bad_outcome.search_results
    assert all(
        item["downloaded_modid"] is None for item in bad_outcome.search_results
    )


def test_429_reads_reset_header_waits_and_retries(tmp_path):
    clock = Clock()
    server = FakeModrinth()
    server.add_project(project_id="p1", slug="test-mod", title="Test Mod", modid="testmod")
    server.search_override = []
    original = server.__call__

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search") and not server.requests:
            server.requests.append(str(request.url))
            return httpx.Response(
                429,
                headers={"X-Ratelimit-Remaining": "0", "X-Ratelimit-Reset": "7"},
                json={"error": "rate limited"},
            )
        return original(request)

    resolver = ModrinthResolver(
        transport=httpx.MockTransport(handler),
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
        download_dir=tmp_path / "rate-job",
        max_retries=2,
        low_remaining_threshold=0,
    )
    try:
        results = resolver.search("Test Mod 1.20.1")
    finally:
        resolver.close()
        resolver.cleanup_downloads()
    assert results and results[0]["title"] == "Test Mod"
    assert clock.sleeps and clock.sleeps[0] >= 7.0
    assert len(server.requests) == 2  # first 429 + one retry


def test_low_remaining_header_proactively_throttles_next_request(tmp_path):
    clock = Clock()

    class Handler(FakeModrinth):
        def __init__(self) -> None:
            super().__init__()
            self.search_calls = 0

        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(str(request.url))
            if request.url.path.endswith("/search"):
                self.search_calls += 1
                return httpx.Response(
                    200,
                    headers={"X-Ratelimit-Remaining": "2", "X-Ratelimit-Reset": "3"},
                    json={"hits": []},
                )
            return httpx.Response(404)

    server = Handler()
    resolver = ModrinthResolver(
        transport=httpx.MockTransport(server),
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
        download_dir=tmp_path / "throttle-job",
    )
    try:
        resolver.search("first")
        resolver.search("second")
    finally:
        resolver.close()
        resolver.cleanup_downloads()
    assert server.search_calls == 2
    assert clock.sleeps
    assert 0 < clock.sleeps[0] <= 2.0


def test_search_no_high_match_does_not_use_slug_or_filename(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(
        project_id="proj-mystery",
        slug="mystery-mod",
        title="Completely Different Thing",
        modid="different_mod",
    )
    outcomes, status = _resolve(server, [jar], tmp_path)
    outcome = outcomes[jar.as_posix()]
    assert outcome.modid is None
    assert outcome.source == "none"
    assert outcome.confidence == 0.0
    assert outcome.needs_confirmation is False
    assert status.errors
    assert UNABLE_TO_CONFIRM_MESSAGE in status.errors[-1]
    assert outcome.search_results and all(
        item["downloaded_modid"] is None for item in outcome.search_results
    )
    assert outcome.download_path is None
    assert not any(path.is_file() for path in (tmp_path / "downloads").rglob("*.jar"))


def test_multiple_high_candidates_require_user_confirmation_then_selection(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(project_id="p1", slug="test-mod-one", title="Test Mod", modid="mod_one")
    server.add_project(project_id="p2", slug="test-mod-two", title="Test Mod", modid="mod_two")
    download_dir = tmp_path / "downloads" / "ambiguous-job"
    outcomes, status = _resolve(
        server, [jar], tmp_path, keep=True, download_dir=download_dir
    )
    outcome = outcomes[jar.as_posix()]
    assert status.needs_confirmation is True
    assert outcome.needs_confirmation is True
    assert outcome.modid is None
    assert outcome.confidence == 0.0
    assert len(outcome.candidates) == 2
    assert all(item["selected"] is False for item in outcome.candidates)
    assert {item["modid"] for item in outcome.candidates} == {"mod_one", "mod_two"}
    assert all(
        item["source"] == "modrinth_download" for item in outcome.candidates
    )
    assert all(item["selected"] is False for item in outcome.candidates)
    assert outcome.download_path is None
    assert not any(path.is_file() for path in download_dir.rglob("*.jar"))
    assert all(
        item["downloaded_modid"] in {"mod_one", "mod_two"}
        for item in outcome.search_results
    )

    chosen = next(item for item in outcome.candidates if item["modid"] == "mod_two")
    selection_file = tmp_path / "modrinth-selection.json"
    selection_file.write_text(
        json.dumps(
            {
                "version": 1,
                "selections": [
                    {
                        "jar": jar.as_posix(),
                        "chosen": chosen,
                        "candidates": outcome.candidates,
                        "modid_search_query": outcome.search_query,
                        "modid_search_results": outcome.search_results,
                        "nested_jars": outcome.nested_jars,
                        "modid_resolution_warnings": outcome.warnings,
                        "modid_download_path": None,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    before = len(server.requests)
    selected_outcomes, selected_status = _resolve(
        server,
        [jar],
        tmp_path,
        selection_path=selection_file,
        download_dir=download_dir,
    )
    assert len(server.requests) == before  # selection never re-downloads
    selected = selected_outcomes[jar.as_posix()]
    assert selected.modid == "mod_two"
    assert selected.source == "modrinth_download"
    assert selected.confidence == 0.95
    assert selected.needs_confirmation is False
    assert selected_status.needs_confirmation is False
    assert [
        (item["modid"], item["selected"]) for item in selected.candidates
    ] == [("mod_one", False), ("mod_two", True)]
    assert selected.search_query == outcome.search_query
    assert selected.search_results == outcome.search_results


def test_multiple_matching_versions_are_not_auto_selected(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(project_id="p1", slug="test-mod", title="Test Mod", modid="mod_a")
    # Add a second matching version/file for the same project, with another modId.
    second_path, second_bytes = _candidate_jar(
        tmp_path / "second.jar", modid="mod_b", name="Test Mod", version="1.0.0"
    )
    second_url = "https://cdn.example.test/p1/second.jar"
    server.downloads[second_url] = second_bytes
    server.versions["p1"].append(
        {
            "id": "version-p1-second",
            "project_id": "p1",
            "version_number": "1.0.0",
            "name": "1.0.0",
            "loaders": ["forge"],
            "game_versions": ["1.20.1"],
            "files": [
                {
                    "url": second_url,
                    "filename": "mystery-mod-1.0.0.jar",
                    "primary": True,
                    "size": len(second_bytes),
                    "hashes": {
                        "sha1": hashlib.sha1(second_bytes).hexdigest(),
                        "sha512": hashlib.sha512(second_bytes).hexdigest(),
                    },
                }
            ],
        }
    )
    outcomes, status = _resolve(server, [jar], tmp_path)
    outcome = outcomes[jar.as_posix()]
    assert status.needs_confirmation is True
    assert outcome.modid is None
    assert outcome.confidence == 0.0
    assert len(outcome.candidates) == 2
    assert all(item["selected"] is False for item in outcome.candidates)
    assert {item["modid"] for item in outcome.candidates} == {"mod_a", "mod_b"}


def test_missing_modid_in_downloaded_metadata_fails_instead_of_using_slug(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    content = _write_jar(
        tmp_path / "bad-candidate.jar",
        {
            "META-INF/mods.toml": '[[mods]]\ndisplayName="Test Mod"\nversion="1.0.0"\n',
            "assets/unknown/lang/en_us.json": json.dumps({"a": "A"}),
        },
    ).read_bytes()
    server.add_project(
        project_id="p1",
        slug="slug-not-id",
        title="Test Mod",
        modid="unused",
        content=content,
    )
    outcomes, status = _resolve(server, [jar], tmp_path, keep=True)
    outcome = outcomes[jar.as_posix()]
    assert outcome.modid is None
    assert outcome.source == "none"
    assert outcome.confidence == 0.0
    assert status.errors
    assert outcome.search_results
    assert outcome.search_results[0]["downloaded_modid"] is None
    assert outcome.download_path is None
    assert not list((tmp_path / "downloads").rglob("*.jar"))


def test_cross_validation_rejects_mismatched_author_and_version(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar", author="Tester")
    server = FakeModrinth()
    wrong_author_content = _candidate_bytes(
        modid="author_mod", name="Test Mod", version="1.0.0", author="Someone Else"
    )
    server.add_project(
        project_id="p-author",
        slug="test-mod-author",
        title="Test Mod",
        filename="mystery-mod-1.0.0.jar",
        content=wrong_author_content,
    )
    outcomes, status = _resolve(server, [jar], tmp_path)
    outcome = outcomes[jar.as_posix()]
    assert outcome.modid is None
    assert outcome.confidence == 0.0
    assert outcome.candidates == []
    assert status.errors
    assert outcome.search_results[0]["downloaded_modid"] == "author_mod"
    assert not any(path.is_file() for path in (tmp_path / "downloads").rglob("*.jar"))

    server2 = FakeModrinth()
    wrong_version_content = _candidate_bytes(
        modid="version_mod", name="Test Mod", version="2.0.0", author="Tester"
    )
    server2.add_project(
        project_id="p-version",
        slug="test-mod-version",
        title="Test Mod",
        version_number="2.0.0",
        filename="mystery-mod-2.0.0.jar",
        content=wrong_version_content,
    )
    outcomes2, status2 = _resolve(server2, [jar], tmp_path)
    outcome2 = outcomes2[jar.as_posix()]
    assert outcome2.modid is None
    assert outcome2.candidates == []
    assert status2.errors
    assert "不一致" in status2.errors[-1]
    assert outcome2.search_results[0]["downloaded_modid"] == "version_mod"


def test_primary_file_wins_over_closer_named_non_primary_file(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(project_id="p1", slug="test-mod", title="Test Mod", modid="primary_mod")
    primary_url = next(iter(server.downloads))
    primary_version = server.versions["p1"][0]
    primary_file = primary_version["files"][0]
    # Keep the correct content at the primary URL, and give a closer filename to
    # a secondary non-primary file with a different modId.
    secondary_url = "https://cdn.example.test/p1/mystery-mod-1.0.0.jar"
    server.downloads[secondary_url] = _candidate_bytes(
        modid="secondary_mod", name="Test Mod", version="1.0.0"
    )
    primary_version["files"] = [
        {
            "url": secondary_url,
            "filename": "mystery-mod-1.0.0.jar",
            "primary": False,
            "size": len(server.downloads[secondary_url]),
            "hashes": {
                "sha1": hashlib.sha1(server.downloads[secondary_url]).hexdigest(),
                "sha512": hashlib.sha512(server.downloads[secondary_url]).hexdigest(),
            },
        },
        primary_file,
    ]
    outcomes, status = _resolve(server, [jar], tmp_path)
    outcome = outcomes[jar.as_posix()]
    assert status.errors == []
    assert outcome.modid == "primary_mod"
    assert outcome.candidates[0]["file_name"] == primary_file["filename"]
    assert outcome.candidates[0]["file_name"] != "mystery-mod-1.0.0.jar"
    assert primary_url in server.requests


def test_cancel_during_metadata_parse_deletes_temp_even_when_keep_checked(
    tmp_path, monkeypatch
):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(project_id="p1", slug="test-mod", title="Test Mod", modid="testmod")
    cancel_event = threading.Event()
    import src.modid_resolver as resolver_module

    real_inspect = resolver_module.inspect_jar_metadata

    def cancelling_inspect(path, **kwargs):
        result = real_inspect(path, **kwargs)
        if Path(path).resolve() != jar.resolve():
            cancel_event.set()
        return result

    monkeypatch.setattr(resolver_module, "inspect_jar_metadata", cancelling_inspect)
    download_dir = tmp_path / "downloads" / "cancel-job"
    outcomes, status = _resolve(
        server,
        [jar],
        tmp_path,
        keep=True,
        cancel_event=cancel_event,
        download_dir=download_dir,
    )
    outcome = outcomes[jar.as_posix()]
    assert status.cancelled is True
    assert outcome.modid is None
    assert outcome.source == "none"
    assert outcome.confidence == 0.0
    assert outcome.download_path is None
    assert not any(path.is_file() for path in download_dir.rglob("*"))


def test_cancel_before_requests_writes_no_final_id_and_no_downloads(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(project_id="p1", slug="test-mod", title="Test Mod", modid="testmod")
    event = threading.Event()
    event.set()
    download_dir = tmp_path / "downloads" / "early-cancel"
    outcomes, status = _resolve(
        server, [jar], tmp_path, keep=True, cancel_event=event, download_dir=download_dir
    )
    assert status.cancelled is True
    assert server.requests == []
    assert all(item.modid is None for item in outcomes.values())
    assert all(item.download_path is None for item in outcomes.values())
    assert not any(path.is_file() for path in download_dir.rglob("*"))


def test_multi_jar_network_resolution_is_serial_and_independent_of_translate_concurrency(
    tmp_path,
):
    alpha = _user_jar(tmp_path / "alpha-mod-1.0.0.jar", name="Alpha Mod", version="1.0.0", asset="alpha")
    beta = _user_jar(tmp_path / "beta-mod-1.0.0.jar", name="Beta Mod", version="1.0.0", asset="beta")
    server = FakeModrinth()
    server.add_project(project_id="alpha", slug="alpha-mod", title="Alpha Mod", modid="alpha_mod", filename="alpha-mod-1.0.0.jar")
    server.add_project(project_id="beta", slug="beta-mod", title="Beta Mod", modid="beta_mod", filename="beta-mod-1.0.0.jar")
    values = {
        "input_paths": [str(alpha), str(beta)],
        "scan_output": str(tmp_path / "scan"),
        "mc_version": "1.20.1",
        "max_concurrency": 16,
    }
    scan_args = build_cli_arguments("scan", values)
    assert "--max-concurrency" not in scan_args
    translate_args = build_cli_arguments(
        "translate",
        {**values, "scan_report": str(tmp_path / "scan" / "scan_report.json"), "translate_output": str(tmp_path / "translate"), "target_language": "zh_cn"},
    )
    assert "--max-concurrency" in translate_args  # translation concurrency is separate

    outcomes, status = _resolve(server, [alpha, beta], tmp_path, download_dir=tmp_path / "downloads" / "multi-job")
    assert status.errors == []
    assert outcomes[alpha.as_posix()].modid == "alpha_mod"
    assert outcomes[beta.as_posix()].modid == "beta_mod"
    kinds = []
    for url in server.requests:
        path = httpx.URL(url).path
        if path.endswith("/search"):
            kinds.append("search")
        elif "/version" in path:
            kinds.append("versions")
        else:
            kinds.append("download")
    assert kinds == ["search", "versions", "download", "search", "versions", "download"]
    assert server.max_active == 1
    assert any("Alpha" in url or "alpha" in url for url in server.requests[:3])


def test_modrinth_5xx_retries_with_exponential_backoff_then_succeeds(tmp_path):
    clock = Clock()
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(project_id="p1", slug="test-mod", title="Test Mod", modid="testmod")
    calls = {"search": 0}
    original = server.__call__

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/search"):
            calls["search"] += 1
            if calls["search"] <= 2:
                server.requests.append(str(request.url))
                return httpx.Response(503, json={"error": "temporary"})
        return original(request)

    outcomes, status = resolve_all_modids(
        [jar],
        mc_version="1.20.1",
        keep_downloads=False,
        download_dir=tmp_path / "downloads" / "retry-job",
        transport=httpx.MockTransport(handler),
        sleep_fn=clock.sleep,
        clock_fn=clock.clock,
        max_retries=3,
        backoff_base=0.5,
        log_fn=lambda message: None,
    )
    assert status.errors == []
    assert outcomes[jar.as_posix()].modid == "testmod"
    assert calls["search"] == 3
    assert len(clock.sleeps) >= 2
    assert clock.sleeps[:2] == [0.5, 1.0]


def test_search_results_limit_and_match_score_formula(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    for index in range(7):
        server.hits.append(
            {
                "project_id": f"p{index}",
                "slug": f"other-{index}",
                "title": f"Other {index}",
                "description": "d",
                "loaders": ["fabric"],
                "game_versions": ["1.19.2"],
            }
        )
    outcomes, status = _resolve(server, [jar], tmp_path)
    # All low matches -> no download and at most 5 search result projections.
    assert len(outcomes[jar.as_posix()].search_results) <= 5
    assert len(outcomes[jar.as_posix()].search_results) == 5
    assert all(
        set(item)
        == {
            "project_id",
            "slug",
            "title",
            "description",
            "loaders",
            "game_versions",
            "downloaded_modid",
            "match_score",
        }
        for item in outcomes[jar.as_posix()].search_results
    )
    assert all(item["downloaded_modid"] is None for item in outcomes[jar.as_posix()].search_results)
    assert all(0.0 <= item["match_score"] <= 1.0 for item in outcomes[jar.as_posix()].search_results)

    from src.modid_resolver import ModClues

    clues = ModClues(
        file_name="test-mod-1.0.0.jar",
        names=["Test Mod"],
        versions=["1.0.0"],
        loaders=["forge"],
    )
    hit = {
        "title": "Test Mod",
        "slug": "test-mod",
        "loaders": ["forge"],
        "game_versions": ["1.20.1"],
    }
    assert search_match_score(hit, clues, "1.20.1") == 1.0
    assert search_match_score({**hit, "title": "Unrelated", "slug": "unrelated"}, clues, "1.20.1") == 0.5
    assert search_match_score({**hit, "title": "Unrelated", "slug": "unrelated", "loaders": ["fabric"]}, clues, "1.20.1") == 0.2
    assert search_match_score({**hit, "title": "Unrelated", "slug": "unrelated", "loaders": ["fabric"], "game_versions": ["1.19.2"]}, clues, "1.20.1") == 0.0


def test_modrinth_explicit_chinese_metadata_is_carried_to_candidate(tmp_path):
    jar = _user_jar(tmp_path / "mystery-mod-1.0.0.jar")
    server = FakeModrinth()
    server.add_project(
        project_id="p1",
        slug="test-mod",
        title="Test Mod",
        modid="testmod",
    )
    server.hits[-1]["title_zh"] = "测试模组"
    server.versions["p1"][0]["display_name_zh"] = "测试模组"
    outcomes, status = _resolve(server, [jar], tmp_path)
    assert status.errors == []
    candidate = outcomes[jar.as_posix()].candidates[0]
    assert candidate["title_zh"] == "测试模组"
    assert candidate["display_name_zh"] == "测试模组"


def test_default_download_root_is_temp_modid_downloads(tmp_path):
    assert DEFAULT_DOWNLOAD_ROOT.name == "mc-lang-packer-downloads"
    assert "Temp" in str(DEFAULT_DOWNLOAD_ROOT) or "tmp" in str(DEFAULT_DOWNLOAD_ROOT).lower()
