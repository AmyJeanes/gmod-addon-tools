"""Compare a packed beta with the last published receipt. Never rewrite the GMA."""
import hashlib
import io
import json
import os
import re
import struct
import subprocess
import sys
import zipfile

SCHEMA = 1
PUBLISHER = "AmyJeanes/gmod-addon-tools/.github/workflows/publish-workshop.yml@"
VERSION_FILE = "lua/tardis/libraries/libraries/libraries/sh_version_generated.lua"


def fingerprint(path, tardis=False):
    with open(path, "rb") as archive:
        def read(size):
            data = archive.read(size)
            if len(data) != size:
                raise ValueError("Truncated GMA")
            return data

        def string():
            value = bytearray()
            while (byte := read(1)) != b"\0":
                value.extend(byte)
            return value.decode()

        def number():
            return struct.unpack("<I", read(4))[0]

        if read(5) != b"GMAD\x03":
            raise ValueError("Expected GMA v3")
        steam_id = read(8).hex()
        read(8)  # creation time
        required = []
        while dependency := string():
            required.append(dependency)
        title = string()
        description = json.loads(string())
        description.pop("ignore", None)
        metadata = [steam_id, required, title, description, string(), number()]

        entries = []
        while number():
            name = string()
            size = struct.unpack("<Q", read(8))[0]
            read(4)  # CRC
            entries.append((name, size))

        files = []
        for name, size in entries:
            digest = hashlib.sha256()
            if tardis and name == VERSION_FILE:
                data = read(size)
                data = re.sub(rb"(?m)^(    Commits = )\d+(?=,\r?$)", rb"\g<1>0", data)
                data = re.sub(rb'(?m)^(    Sha = ")[a-f0-9]+(?="\r?$)', rb'\1', data)
                digest.update(data)
            else:
                while size:
                    chunk = read(min(size, 1024 * 1024))
                    digest.update(chunk)
                    size -= len(chunk)
            files.append((name, digest.hexdigest()))

        payload = json.dumps([metadata, sorted(files)], sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()


def api(endpoint):
    try:
        data = subprocess.check_output(["gh", "api", endpoint], stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as error:
        # A receipt can expire between listing and download. Surface permission
        # and service errors instead of repeatedly publishing on every outage.
        if ("/attempts/" in endpoint or endpoint.endswith("/zip")) and re.search(
                rb"HTTP (404|410)", error.stderr):
            return None
        raise RuntimeError(error.stderr.decode()) from error
    return data if endpoint.endswith("/zip") else json.loads(data)


def latest(repo, item):
    prefix = f"workshop-beta-{item}-"
    candidates = []
    page = 1
    while True:
        artifacts = api(f"repos/{repo}/actions/artifacts?per_page=100&page={page}")["artifacts"]
        candidates.extend(a for a in artifacts if a["name"].startswith(prefix))
        if len(artifacts) < 100:
            break
        page += 1

    # Run IDs and run start times do not order uploads (especially re-runs).
    for artifact in sorted(candidates, key=lambda a: (a["created_at"], a["id"]), reverse=True):
        source = artifact.get("workflow_run") or {}
        match = re.fullmatch(r"(\d+)-(\d+)", artifact["name"][len(prefix):])
        if not match:
            continue
        run_id, attempt = map(int, match.groups())
        if source.get("id") != run_id or not source.get("head_branch"):
            continue
        run = api(f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}")
        if not run:
            return None
        if (run["id"] != run_id or run["run_attempt"] != attempt
                or run["path"] != ".github/workflows/ci.yml"
                or run["head_branch"] != source["head_branch"]
                or run["event"] not in ("push", "workflow_dispatch")
                or run["head_sha"] != source["head_sha"]
                or run["repository"]["full_name"] != repo
                or (run["head_repository"] or {}).get("full_name") != repo):
            continue

        if not any(w["path"] == PUBLISHER + w["sha"] and re.fullmatch("[0-9a-f]{40}", w["sha"])
                   for w in run.get("referenced_workflows") or []):
            continue

        # A deliberate manual upload from another ref can invalidate main's
        # baseline, but can never tell main to skip a publish.
        if run["head_branch"] != "main":
            if run["event"] == "workflow_dispatch":
                return None
            continue

        # Never fall through a trusted newer publication to an older matching digest.
        if artifact["expired"] or artifact["size_in_bytes"] > 16384:
            return None
        try:
            raw = api(f"repos/{repo}/actions/artifacts/{artifact['id']}/zip")
            if raw is None:
                return None
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                if archive.getinfo("receipt.json").file_size > 4096:
                    return None
                receipt = json.loads(archive.read("receipt.json"))
            if (receipt["workshop_id"] == item and receipt["schema"] == SCHEMA
                    and receipt["run_id"] == run_id and receipt["run_attempt"] == attempt
                    and re.fullmatch("[0-9a-f]{64}", receipt["fingerprint"])):
                return receipt["fingerprint"]
        except (KeyError, ValueError, TypeError, zipfile.BadZipFile):
            pass
        return None
    return None


def stale(repo, directory):
    head = api(f"repos/{repo}/git/ref/heads/main")["object"]["sha"]
    checked = subprocess.check_output(["git", "-C", directory, "rev-parse", "HEAD"], text=True).strip()
    if head != checked:
        return f"{repo} has advanced past the checked revision {checked}"
    if directory == "merge":
        # The dispatch may itself still be running. Check its prerequisites.
        runs = api(f"repos/{repo}/actions/workflows/ci.yml/runs?branch=main&event=push&head_sha={head}")
        for run in runs["workflow_runs"]:
            jobs = api(f"repos/{repo}/actions/runs/{run['id']}/jobs")["jobs"]
            passed = {j["name"] for j in jobs if j["conclusion"] == "success"}
            if {"GLua Check", "Typing Check"} <= passed:
                return None
        return f"{repo} checks have not passed for {head}; its green CI will dispatch Doors"
    return None


def evaluate(env, path):
    repo, item = env["GITHUB_REPOSITORY"], env["WORKSHOP_ID"]
    force = env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and env["FORCE"] == "true"
    if not force and env["GITHUB_REF"] == "refs/heads/main":
        reason = stale(repo, "addon")
        if not reason and env["MERGE_REPO"]:
            reason = stale(env["MERGE_REPO"], "merge")
        if reason:
            print(f"::notice::Skipping beta upload: {reason}")
            return None

    digest = fingerprint(path, repo.lower() == "amyjeanes/tardis")
    print(f"Workshop {item} payload v{SCHEMA}: {digest}")
    if force:
        print("Manual force publish; bypassing comparison")
    elif latest(repo, item) == digest:
        print("::notice::Skipping beta upload: packaged payload matches the last published receipt")
        return None
    else:
        print("Payload changed or no usable receipt; publishing beta")
    return digest


def receipt(env, digest):
    return dict(schema=SCHEMA, workshop_id=env["WORKSHOP_ID"], fingerprint=digest,
                run_id=int(env["GITHUB_RUN_ID"]), run_attempt=int(env["GITHUB_RUN_ATTEMPT"]))


if __name__ == "__main__":
    if sys.argv[1:] == ["receipt"]:
        print(json.dumps(receipt(os.environ, os.environ["FINGERPRINT"])))
    else:
        result = evaluate(os.environ, "/tmp/addon/addon.gma")
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print("publish=" + ("true" if result else "false"), file=output)
            if result:
                print("fingerprint=" + result, file=output)
