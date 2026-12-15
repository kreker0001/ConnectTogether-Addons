#!/usr/bin/env python3
"""Собирает ZIP Horizon и манифест для публикации кандидата в GitHub Releases."""

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path, PureWindowsPath
from urllib.parse import quote
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from mirror import download, load_catalog

CATALOG = "https://connecttogether.ru"
REPOSITORY = "kreker0001/ConnectTogether-Addons"
OFFICIAL = "horizon-rust/horizon"
UPSTREAM = os.getenv("HORIZON_UPSTREAM_REPOSITORY") or OFFICIAL
MIRROR = "https://mcp.playhorizon.dev/github/public"
ASSET = "horizon-windows-x64.zip"
WRAPPER = "ConnectTogether.Horizon.exe"
WRAPPER_SHA256 = "012054c63eeb2f6441657a3118b3d1d6803d237b3aa83054430b47183288e350"
NOTICES = "connecttogether-wrapper-notices/"
REQUIRED = {"horizon-client.exe", "horizon-prepare.exe", "research-lock.json"}
BUNDLE = "horizon-windows-x64.zip"
MANIFEST = "Horizon.ctaddon"
RELEASE_URL = f"https://github.com/{REPOSITORY}/releases/download/"
RAW_URL = f"https://raw.githubusercontent.com/{REPOSITORY}/"


class DownloadUnavailable(Exception):
    pass


def curl(url, *args):
    result = subprocess.run([
        "curl", "--silent", "--show-error", "--fail", "--location",
        "--proto", "=https", "--retry", "3", "--connect-timeout", "15",
        "--max-time", "180", "--write-out", "\n%{http_code}", *args, url,
    ], stdout=subprocess.PIPE)
    body, _, status = result.stdout.rpartition(b"\n")
    if result.returncode:
        raise DownloadUnavailable(f"{url} (HTTP {status.decode('ascii')}, curl {result.returncode})")
    return body


def upstream_headers(accept):
    headers = ["--header", f"Accept: {accept}"]
    if token := os.getenv("HORIZON_READ_TOKEN") or os.getenv("GH_TOKEN"):
        headers += ["--header", f"Authorization: Bearer {token}"]
    return headers


def windows_asset(release):
    if (UPSTREAM == OFFICIAL and release["tag_name"] != "nightly") or release["draft"] or not release["published_at"]:
        raise ValueError("Ответ не содержит опубликованную игровую сборку Horizon.")
    for asset in release["assets"]:
        if asset["name"] == ASSET and asset["state"] == "uploaded":
            digest = asset.get("digest")
            if digest is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise ValueError("Некорректная контрольная сумма архива в данных релиза Horizon.")
            return asset, digest[7:] if digest else None
    raise DownloadUnavailable(f"В {release['tag_name']} пока нет {ASSET}.")


def fetch_upstream(destination):
    if not re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", UPSTREAM) or UPSTREAM.split("/")[1] in (".", ".."):
        raise ValueError("HORIZON_UPSTREAM_REPOSITORY должен иметь формат владелец/репозиторий.")
    api = f"https://api.github.com/repos/{UPSTREAM}"
    failures = []
    digest = size = None
    tag = "nightly"
    try:
        headers = upstream_headers("application/vnd.github+json")
        if UPSTREAM == OFFICIAL:
            release = json.loads(curl(f"{api}/releases/tags/nightly", *headers))
        else:
            releases = json.loads(curl(f"{api}/releases?per_page=30", *headers))
            candidates = (r for r in releases if not r["draft"] and r["published_at"]
                          and any(a["name"] == ASSET and a["state"] == "uploaded" for a in r["assets"]))
            release = max(candidates, key=lambda r: r["published_at"], default=None)
            if release is None:
                raise DownloadUnavailable(f"В релизах {UPSTREAM} пока нет {ASSET}.")
            tag = release["tag_name"]
        asset, digest = windows_asset(release)
        size = asset["size"]
        sha = fetch_zip(f"{api}/releases/assets/{int(asset['id'])}", digest, destination,
                        *upstream_headers("application/octet-stream"), size=size)
        return tag, sha
    except DownloadUnavailable as error:
        failures.append(str(error))

    if not digest and UPSTREAM == OFFICIAL:
        # Use the same cached query as the launcher. Kira serves metadata, not ZIP files.
        try:
            releases = json.loads(curl(f"{MIRROR}/repos/{OFFICIAL}/releases?per_page=100"))
            nightly = next((r for r in releases if r["tag_name"] == "nightly"), None)
            if nightly:
                asset, digest = windows_asset(nightly)
                size = asset["size"]
        except DownloadUnavailable as error:
            failures.append(str(error))

    # Release downloads and their checksum file do not require an API request.
    direct = f"https://github.com/{UPSTREAM}/releases/download/{quote(tag, safe='')}"
    try:
        if not digest:
            sums = curl(f"{direct}/SHA256SUMS").decode("utf-8")
            checks = re.findall(rf"^([0-9a-fA-F]{{64}})[ \t]+\*?{re.escape(ASSET)}\r?$", sums, re.MULTILINE)
            if len(checks) != 1:
                raise ValueError(f"В SHA256SUMS должна быть ровно одна запись для {ASSET}.")
            digest = checks[0].lower()
        return tag, fetch_zip(f"{direct}/{ASSET}", digest, destination, size=size)
    except DownloadUnavailable as error:
        failures.append(str(error))
    raise DownloadUnavailable("Не удалось получить новую сборку Horizon. " + "; ".join(failures))


def fetch_zip(url, digest, destination, *headers, size=None):
    curl(url, *headers, "--output", str(destination))
    if size is not None and destination.stat().st_size != size:
        raise ValueError(f"Размер ZIP {url} не совпадает с данными релиза.")
    with destination.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest and actual != digest:
        raise ValueError(f"SHA-256 архива {url} изменился. Повторите проверку.")
    return actual


def members(archive):
    files = {}
    for entry in archive.infolist():
        name = entry.filename
        parts = name.rstrip("/").split("/")
        if any(part in {"", ".", ".."} or part.endswith((" ", "."))
               or re.search(r'[\\:*?"<>|\x00-\x1f]', part)
               or PureWindowsPath(part).is_reserved() for part in parts):
            raise ValueError(f"Недопустимый путь в ZIP: {name!r}")
        if entry.external_attr >> 16 & 0o170000 == 0o120000:
            raise ValueError(f"Символьная ссылка в ZIP: {name!r}")
        if not entry.is_dir():
            key = name.casefold()
            if key in files:
                raise ValueError(f"Повторяющийся путь в ZIP: {name!r}")
            files[key] = entry
    if "research-lock.json" not in files:
        roots = {name.split("/")[0] for name in files}
        if len(roots) != 1 or any("/" not in name for name in files):
            raise ValueError("Не удалось определить корневую папку ZIP.")
        files = {name.split("/", 1)[1]: entry for name, entry in files.items()}
    return files


def write_bundle(base, base_files, upstream, upstream_files, destination):
    wrapper_key = WRAPPER.casefold()
    preserved = {name for name in base_files if name == wrapper_key or name.startswith(NOTICES)}
    if wrapper_key not in preserved or not any(name.startswith(NOTICES) for name in preserved):
        raise ValueError("В опубликованном ZIP нет обёртки или её лицензий.")
    if hashlib.sha256(base.read(base_files[wrapper_key])).hexdigest() != WRAPPER_SHA256:
        raise ValueError("В каталоге другая сборка обёртки. Проверьте её перед автоматической упаковкой.")
    if preserved.intersection(upstream_files) or "server.jar" in upstream_files:
        raise ValueError("В ZIP Horizon появились файлы, конфликтующие со схемой установки.")

    with ZipFile(destination, "w", compression=ZIP_DEFLATED, compresslevel=6) as result:
        for archive, files, names in [(upstream, upstream_files, upstream_files), (base, base_files, preserved)]:
            for name in sorted(names):
                entry = files[name]
                # Убираем только общий корень, сохраняя регистр имён файлов Horizon.
                path = "/".join(entry.filename.split("/")[-len(name.split("/")):])
                result.writestr(ZipInfo(path), archive.read(entry), compress_type=ZIP_DEFLATED, compresslevel=6)


def add_server_settings(manifest):
    java_example = Path(__file__).resolve().parents[1] / "examples" / "minecraft" / "addon.json"
    java = json.loads(java_example.read_text(encoding="utf-8"))
    java_settings = {setting["id"]: setting for setting in java["settings"]}
    config = next(item for item in manifest["config"] if item["file"] == "server.properties"
                  and item["format"] == "properties")["set"]
    settings = manifest.setdefault("settings", [])
    existing = {setting["id"] for setting in settings}
    config["enable-query"] = "false"
    for property_name, setting_id in (
        ("level-seed", "seed"),
        ("gamemode", "gamemode"),
        ("difficulty", "difficulty"),
        ("allow-flight", "allow-flight"),
        ("force-gamemode", "force-gamemode"),
        ("spawn-protection", "spawn-protection"),
        ("require-resource-pack", "require-resource-pack"),
        ("resource-pack", "resource-pack"),
        ("resource-pack-prompt", "resource-pack-prompt"),
    ):
        if setting_id not in existing:
            settings.append(java_settings[setting_id])
        config[property_name] = f"{{setting:{setting_id}}}"


def build(published, upstream_tag, upstream_sha, output, scratch):
    manifest = copy.deepcopy(published)
    add_server_settings(manifest)
    server = next(item for item in published["install"] if item["id"] == "server")
    server_jar = next(item for item in published["install"] if item["id"] == "minecraft-server")
    if {item["id"] for item in published["install"]} != {"server", "minecraft-server"}:
        raise ValueError("Изменилась схема установки Horizon из каталога.")
    raw_bundle = re.escape(RAW_URL) + r"[0-9a-f]{40}/ct-horizon-server-[0-9.]+-win-x64\.zip"
    release_bundle = re.escape(RELEASE_URL) + r"horizon-addon-[0-9.]+-[0-9a-f]{20}/" + re.escape(BUNDLE)
    if not re.fullmatch(f"(?:{raw_bundle}|{release_bundle})", server["url"]) or not re.fullmatch(
        r"[0-9a-fA-F]{64}", server.get("sha256", "")
    ):
        raise ValueError("Неизвестный источник опубликованного ZIP с обёрткой.")

    upstream_path = scratch / "upstream.zip"
    base_path = scratch / "published.zip"
    fetch_zip(server["url"], server["sha256"].lower(), base_path)

    with ZipFile(base_path) as base, ZipFile(upstream_path) as upstream:
        base_files = members(base)
        upstream_files = members(upstream)
        if not REQUIRED.issubset(upstream_files):
            raise ValueError("В новом ZIP нет файлов для запуска или подготовки Horizon.")
        lock = json.loads(upstream.read(upstream_files["research-lock.json"]))["minecraft"]
        if (lock["version"], lock["java_major"], lock["server_sha1"]) != ("26.3", 25, server_jar["sha1"]):
            raise ValueError("Новый релиз требует другую версию Minecraft, Java или server.jar. Проверьте обёртку.")
        installed = {name for name in base_files if name != WRAPPER.casefold() and not name.startswith(NOTICES)}
        if manifest == published and installed == upstream_files.keys() and all(
            base_files[name].CRC == entry.CRC and base_files[name].file_size == entry.file_size
            for name, entry in upstream_files.items()
        ):
            print("Опубликованный аддон уже содержит эту сборку Horizon.")
            return

        manifest_dir = output / "check" / "horizon"
        manifest_dir.mkdir(parents=True)
        bundle_path = output / BUNDLE
        write_bundle(base, base_files, upstream, upstream_files, bundle_path)

    with bundle_path.open("rb") as stream:
        bundle_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    key = hashlib.sha256(json.dumps([manifest, upstream_sha, bundle_sha], sort_keys=True).encode()).hexdigest()[:20]
    major, minor, patch = map(int, manifest["version"].split("."))
    manifest["version"] = f"{major}.{minor}.{patch + 1}"
    tag = f"horizon-addon-{manifest['version']}-{key}"
    candidate = next(item for item in manifest["install"] if item["id"] == "server")
    candidate.update(url=f"{RELEASE_URL}{tag}/{BUNDLE}", sha256=bundle_sha, extract=True)
    candidate.pop("stripRoot", None)
    data = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    if len(data) > 10 * 1024:
        raise ValueError("Манифест превышает 10 КБ.")
    (manifest_dir / "addon.json").write_bytes(data)
    (output / MANIFEST).write_bytes(data)
    (output / "release-tag").write_text(tag, encoding="ascii")
    (output / "release-notes.md").write_text(
        f"Сборка Horizon из [игрового релиза](https://github.com/{UPSTREAM}/releases/tag/{quote(upstream_tag, safe='')}).\n\n"
        f"SHA-256 исходного ZIP: `{upstream_sha}`.\n\n"
        "Скачайте Horizon.ctaddon и проверьте установку, первый запуск на Windows и вход второго игрока. "
        "После проверки отправьте файл на рассмотрение через ConnectTogether.\n",
        encoding="utf-8",
    )


def main(output):
    with tempfile.TemporaryDirectory() as directory:
        scratch = Path(directory)
        tag, upstream_sha = fetch_upstream(scratch / "upstream.zip")
        entry = next(entry for entry in load_catalog(CATALOG) if entry["id"] == "horizon")
        published = json.loads(download(CATALOG, entry))
        build(published, tag, upstream_sha, output, scratch)


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]))
    except DownloadUnavailable as error:
        if summary := os.getenv("GITHUB_STEP_SUMMARY"):
            with open(summary, "a", encoding="utf-8") as stream:
                print(f"Сборка не завершена. {error}\n\n"
                      f"[Ранее подготовленные версии Horizon](https://github.com/{REPOSITORY}/releases?q=horizon-addon)",
                      file=stream)
        raise SystemExit(str(error)) from None
    except (ValueError, KeyError) as error:
        raise SystemExit(str(error)) from None
