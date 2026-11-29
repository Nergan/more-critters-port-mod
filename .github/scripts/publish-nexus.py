# -*- coding: utf-8 -*-
"""Replace the Nexus files for this repository from its GitHub releases.

The mod jar is the main file named "Mod <loader> <minecraft>".
Every other jar in that release is an optional file.
A new upload archives the previous version of the same slot.
The API key is read from NEXUSMODS_API_KEY and is never printed.
"""
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

API = "https://api.nexusmods.com/v3"
GAME = 197


def fail(message):
    print(message)
    raise SystemExit(1)


def key():
    value = os.environ.get("NEXUSMODS_API_KEY", "").strip()
    if not value:
        print("NEXUSMODS_API_KEY is empty. Nexus publish skipped.")
        raise SystemExit(0)
    return value


KEY = key()
PAGE = int(os.environ["NEXUS_PAGE"])
PREFIX = os.environ["NEXUS_PREFIX"]


def api(method, path, body=None, raw=None, content_type="application/json"):
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    req = urllib.request.Request(API + path, data=data, method=method)
    req.add_header("apikey", KEY)
    req.add_header("Application-Name", "nargan-nexus-workflow")
    req.add_header("Application-Version", "1.0.0")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", "nargan-nexus-workflow/1.0.0")
    if data is not None:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=180) as response:
            text = response.read().decode()
            return response.status, json.loads(text) if text else {}
    except urllib.error.HTTPError as error:
        return error.code, error.read(300).decode("utf-8", "replace")


def put_bytes(url, payload):
    req = urllib.request.Request(url, data=payload, method="PUT")
    req.add_header("Content-Type", "application/octet-stream")
    req.add_header("Content-Length", str(len(payload)))
    with urllib.request.urlopen(req, timeout=180) as response:
        return (response.headers.get("ETag") or "").replace('"', "")


def slot_name(tag):
    parts = tag.split("-")
    loader = {"neoforge": "NeoForge", "fabric": "Fabric", "forge": "Forge"}.get(parts[-1], parts[-1])
    return "Mod " + loader + " " + "-".join(parts[1:-1])


def version_of(filename):
    stem = filename[:-4] if filename.endswith(".jar") else filename
    stem = stem.split("+", 1)[0]
    numbers = re.findall(r"\d+\.\d+(?:\.\d+)*", stem)
    version = numbers[-1] if numbers else "1.0.0"
    version = re.sub(r"[^a-zA-Z0-9.-]", "", version) or "1.0.0"
    return version[:50]


def label_of(filename):
    stem = filename[:-4] if filename.lower().endswith(".jar") else filename
    stem = stem.replace("+", " ")
    stem = re.sub(r"[^a-zA-Z0-9 _'().-]", " ", stem)
    stem = re.sub(r" +", " ", stem).strip()
    return (stem or "library")[:50]


def upload_zip(zip_path):
    size = zip_path.stat().st_size
    status, created = api("POST", "/uploads/multipart", {"filename": zip_path.name, "size_bytes": str(size)})
    if status not in (200, 201) or not isinstance(created, dict):
        print("  multipart", status)
        return None
    data = created.get("data") or created
    upload_id = data["id"]
    payload = zip_path.read_bytes()
    part_size = int(data["part_size_bytes"])
    parts = []
    for index, url in enumerate(data["part_presigned_urls"], start=1):
        etag = put_bytes(url, payload[(index - 1) * part_size:index * part_size])
        if not etag:
            print("  part", index, "no etag")
            return None
        parts.append((index, etag))
    xml = "<CompleteMultipartUpload>" + "".join(
        f"<Part><PartNumber>{number}</PartNumber><ETag>{etag}</ETag></Part>" for number, etag in parts
    ) + "</CompleteMultipartUpload>"
    req = urllib.request.Request(data["complete_presigned_url"], data=xml.encode(), method="POST")
    req.add_header("Content-Type", "application/xml")
    with urllib.request.urlopen(req, timeout=180) as response:
        print("  complete", response.status)
    status, _finalised = api("POST", f"/uploads/{upload_id}/finalise")
    if status not in (200, 201):
        print("  finalise", status)
        return None
    for _ in range(40):
        status, row = api("GET", f"/uploads/{upload_id}")
        state = ((row.get("data") or {}) if isinstance(row, dict) else {}).get("state")
        if state == "available":
            return upload_id
        if state in ("failed", "error"):
            print("  state", state)
            return None
        time.sleep(2)
    print("  poll timeout")
    return None


def files_by_name(mod_id):
    status, body = api("GET", f"/mods/{mod_id}/files")
    if status != 200 or not isinstance(body, dict):
        print("  list", status)
        return {}
    found = {}
    for row in (body.get("data") or {}).get("mod_files") or []:
        found[str(row.get("name") or "")] = str(row.get("id") or "")
    return found


def publish(mod_id, file_id, upload_id, name, version, category):
    body = {
        "upload_id": upload_id,
        "name": name[:50],
        "version": version[:50],
        "file_category": category,
        "description": "GitHub release"[:255],
        "archive_existing_file": True,
        "update_mod_version": category == "main",
        "allow_mod_manager_download": True,
        "primary_mod_manager_download": category == "main",
    }
    if file_id:
        status, result = api("POST", f"/mod-files/{file_id}/versions", body)
    else:
        body["mod_id"] = mod_id
        status, result = api("POST", "/mod-files", body)
    print("  save", name, status, "ok" if isinstance(result, dict) else str(result)[:120])


def repo_name():
    raw = subprocess.check_output(["gh", "repo", "view", "--json", "nameWithOwner"], text=True)
    return json.loads(raw)["nameWithOwner"]


def releases(repo):
    raw = subprocess.check_output(
        ["gh", "release", "list", "--repo", repo, "--limit", "20", "--json", "tagName"],
        text=True,
    )
    return [row["tagName"] for row in json.loads(raw) if row["tagName"].startswith("minecraft-")]


def jars(repo, tag, folder):
    subprocess.check_call(
        ["gh", "release", "download", tag, "--repo", repo, "--pattern", "*.jar", "--dir", str(folder), "--clobber"],
        stdout=subprocess.DEVNULL,
    )
    return sorted(folder.glob("*.jar"))


def main():
    status, body = api("GET", f"/games/minecraft/mods/{PAGE}")
    if status != 200 or not isinstance(body, dict):
        fail(f"page {PAGE} get {status}")
    mod_id = (body.get("data") or body).get("id") or ((GAME << 32) | PAGE)
    known = files_by_name(mod_id)
    repo = os.environ.get("GITHUB_REPOSITORY") or repo_name()
    print("page", PAGE, "repo", repo)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        for tag in releases(repo):
            folder = root / tag
            folder.mkdir()
            print("release", tag)
            for jar in jars(repo, tag, folder):
                main_file = jar.name.startswith(PREFIX)
                name = slot_name(tag) if main_file else label_of(jar.name)
                zip_path = jar.with_suffix(".zip")
                with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    archive.write(jar, jar.name)
                upload_id = upload_zip(zip_path)
                if not upload_id:
                    continue
                publish(
                    mod_id,
                    known.get(name, ""),
                    upload_id,
                    name,
                    version_of(jar.name),
                    "main" if main_file else "optional",
                )


if __name__ == "__main__":
    main()
