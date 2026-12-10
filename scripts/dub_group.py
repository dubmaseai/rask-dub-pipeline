#!/usr/bin/env python3
"""
Stage 2 (one runner per account group): dub the chunks assigned to this group
and place the results in <workdir>/dubbed/part_XXX.mp4.

Each group is handled by its own GitHub Actions runner. The runner uploads the
dubbed files as an artifact; the merge job collects them.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))
import common  # noqa: E402
import rask_voice  # noqa: E402


def load_json(path):
    with open(path) as f:
        return json.load(f)


def relogin(acc: dict) -> dict:
    if acc.get("email") and acc.get("password"):
        tok = common.login(acc["email"], acc["password"])
        acc = dict(acc)
        acc["id_token"] = tok["IdToken"]
        acc["access_token"] = tok.get("AccessToken")
        acc["refresh_token"] = tok.get("RefreshToken")
        return acc
    return acc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default="work")
    ap.add_argument("--group", type=int, required=True)
    ap.add_argument("--auto-signup", action="store_true")
    args = ap.parse_args()

    work = args.workdir
    groups = load_json(os.path.join(work, "groups.json"))
    meta = load_json(os.path.join(work, "meta.json"))
    group = next(g for g in groups if int(g["index"]) == args.group)
    todo = group["chunks"]
    print(f"[group {args.group}] chunks={todo} total={group['total_seconds']}s", flush=True)

    used: set = set()
    acc = common.resolve_account(args.group, auto_signup=args.auto_signup,
                                 used=used, log_fn=print)
    used.add(common.account_key(acc))
    print(f"[group {args.group}] account={acc.get('email')} space={acc['space_id']}", flush=True)

    os.makedirs(os.path.join(work, "dubbed"), exist_ok=True)
    results = []
    for idx in todo:
        src = os.path.join(work, "chunks", f"part_{idx:03d}.mp4")
        out = os.path.join(work, "dubbed", f"part_{idx:03d}.mp4")
        if os.path.exists(out) and os.path.getsize(out) > 1000:
            print(f"[group {args.group}] part {idx} already done", flush=True)
            results.append({"index": idx, "video": out, "skipped": True})
            continue

        name = f"{os.path.basename(work)}_part{idx:03d}_{meta['dst_lang']}"
        attempt = 0
        while True:
            attempt += 1
            try:
                res = common.dub_chunk(acc, src, meta["src_lang"], meta["dst_lang"],
                                       name, out, log_fn=print,
                                       prompt=meta.get("prompt"))
                res["index"] = idx
                # Keep the transcript + segment audio in the same artifact: the
                # review stage runs later, on another runner, and must not
                # depend on presigned URLs (1h) or on Rask being up.
                try:
                    rask_voice.save_chunk_assets(acc, res["project_id"],
                                                 os.path.join(work, "dubbed"), idx)
                    print(f"[group {args.group}] part {idx} transcript saved", flush=True)
                except Exception as e:
                    print(f"[group {args.group}] [warn] transcript save failed: {e}", flush=True)
                results.append(res)
                print(f"[group {args.group}] part {idx} done -> {out}", flush=True)
                break
            except common.QuotaExceeded as e:
                print(f"[group {args.group}] quota exhausted: {e}", flush=True)
                used.add(common.account_key(acc))
                print("[group] rotating to another account ...", flush=True)
                acc = common.resolve_account(args.group, auto_signup=args.auto_signup,
                                             used=used, log_fn=print)
                used.add(common.account_key(acc))
                print(f"[group] new account: {acc.get('email')}", flush=True)
                if attempt >= 4:
                    raise
            except Exception as e:
                msg = str(e)
                print(f"[group {args.group}] part {idx} attempt {attempt} failed: {msg}", flush=True)
                if attempt >= 3:
                    raise
                if "401" in msg or "credentials" in msg.lower():
                    acc = relogin(acc)
                time.sleep(5)

    out_json = os.path.join(work, "dubbed", f"group_{args.group}.json")
    # Only a refresh token is stored (no password): the review stage may run
    # hours later and needs to re-sign its Rask calls.
    account_ref = {
        "email": acc.get("email"),
        "space_id": acc.get("space_id"),
        "refresh_token": acc.get("refresh_token"),
        "id_token": acc.get("id_token"),
    }
    with open(out_json, "w") as f:
        json.dump({"group": args.group, "account": account_ref, "results": results}, f, indent=2)
    print(f"[group {args.group}] finished {len(results)} chunk(s)", flush=True)


if __name__ == "__main__":
    main()
