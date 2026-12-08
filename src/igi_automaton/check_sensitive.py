"""Refuse participant data, environment details and secrets in a public repository.

Runs from pre-commit (on the staged files) and in CI (on every tracked file). It complements a
secret scanner (gitleaks); it does not replace it. Rules:

  sample-id      a participant pair P<3 digits>-UNC<3 digits>, the core of every IGI sample ID
                 since nomenclature v2, or a v2.3 file-name output block; allowed only for the
                 fictional participants in src/igi_automaton/sensitive_allowlist.yaml
  unc-id         UNC<3 digits> standing alone, same allow-list
  gcs-bucket     a gs:// URI whose bucket is not a documented placeholder
  slack-id       a Slack member or channel id that is not a placeholder
  slack-secret   a Slack token or webhook URL
  sa-email       a service-account address outside the placeholder project
  email          an email address outside the allowed placeholder domains
  private-key    a PEM private key block
  denylist       a literal from the private denylist (real project ids, bucket names, vendor and
                 people names). The denylist lives OUTSIDE the repository, in the file named by
                 $IGI_SENSITIVE_DENYLIST or ~/.config/igi-automaton/denylist.txt, one entry per line.

There is no inline opt-out. A false positive is fixed by changing the text or, for a documented
fictional value, by adding it to the allow-list in a reviewed commit.

Usage: igi-check-sensitive [--all] [--redact] [FILE ...]      exit status 1 when anything is found
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ALLOWLIST = HERE / "sensitive_allowlist.yaml"
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".pdf", ".ico", ".gz", ".zip", ".bam", ".cram", ".woff", ".woff2"}
SELF = {Path(__file__).resolve(), ALLOWLIST.resolve()}

PAIR = re.compile(r"(?<![A-Z0-9])P(\d{3})-UNC(\d{3})(?!\d)")
UNC = re.compile(r"(?<![A-Z0-9-])UNC(\d{3})(?!\d)")
GCS = re.compile(r"gs://([a-z0-9][a-z0-9._-]{1,61}[a-z0-9])")
SLACK_ID = re.compile(r"(?<![A-Za-z0-9])([UCWG][A-Z0-9]{8,11})(?![A-Za-z0-9])")
SLACK_SECRET = re.compile(r"xox[abposr]-[A-Za-z0-9-]{10,}|hooks\.slack\.com/(services|workflows)/[A-Za-z0-9/_-]+")
SA_EMAIL = re.compile(r"[a-z0-9-]+@([a-z0-9-]+)\.iam\.gserviceaccount\.com")
# The last label must be letters, so npm specs such as pkg@3.3.3 are not addresses.
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})(?![A-Za-z0-9.-])")
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")


def load_allowlist() -> dict:
    data = yaml.safe_load(ALLOWLIST.read_text())
    data["pairs"] = {(p[1:], u) for p, u in data["participants"].items()}
    data["uncs"] = set(data["participants"].values()) | set(data.get("unc_numbers", []))
    return data


def load_denylist() -> list[str]:
    path = os.environ.get("IGI_SENSITIVE_DENYLIST") or str(Path.home() / ".config/igi-automaton/denylist.txt")
    p = Path(path)
    if not p.is_file():
        return []
    entries = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and len(line) >= 4:
            entries.append(line.lower())
    return entries


def _slack_like(token: str) -> bool:
    # Slack ids mix letters and digits; plain upper-case words are not ids.
    return sum(c.isdigit() for c in token) >= 2 and sum(c.isalpha() for c in token) >= 3


def scan_text(text: str, allow: dict, deny: list[str]) -> list[tuple[int, str, str]]:
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        for m in PAIR.finditer(line):
            if (m.group(1), m.group(2)) not in allow["pairs"]:
                found.append((n, "sample-id", m.group(0)))
        for m in UNC.finditer(line):
            if m.group(1) not in allow["uncs"]:
                found.append((n, "unc-id", m.group(0)))
        for m in GCS.finditer(line):
            bucket = m.group(1)
            if bucket not in allow.get("bucket_names", []) and \
                    not any(bucket.startswith(p) for p in allow["bucket_prefixes"]):
                found.append((n, "gcs-bucket", m.group(0)))
        for m in SLACK_ID.finditer(line):
            tok = m.group(1)
            if _slack_like(tok) and tok not in allow["slack_ids"]:
                found.append((n, "slack-id", tok))
        for m in SLACK_SECRET.finditer(line):
            found.append((n, "slack-secret", m.group(0)[:12] + "..."))
        for m in SA_EMAIL.finditer(line):
            if m.group(1) not in allow["project_ids"]:
                found.append((n, "sa-email", m.group(0)))
        for m in EMAIL.finditer(line):
            dom = m.group(1).lower()
            if dom.endswith(".iam.gserviceaccount.com"):
                continue
            if not any(dom == d or dom.endswith("." + d) for d in allow["email_domains"]):
                found.append((n, "email", m.group(0)))
        if PRIVATE_KEY.search(line):
            found.append((n, "private-key", "PEM private key"))
        low = line.lower()
        for entry in deny:
            if entry in low:
                found.append((n, "denylist", "<entry from the private denylist>"))
    return found


def tracked_files() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], check=True, capture_output=True, text=True).stdout
    return [f for f in out.split("\0") if f]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--all", action="store_true", help="scan every tracked file")
    ap.add_argument("--redact", action="store_true",
                    help="print rule and line only, never the match (use in CI: its logs are public)")
    ap.add_argument("files", nargs="*")
    args = ap.parse_args(argv)
    files = tracked_files() if args.all else args.files
    allow, deny = load_allowlist(), load_denylist()
    bad = 0
    for f in files:
        p = Path(f)
        if p.suffix.lower() in SKIP_SUFFIXES or not p.is_file() or p.resolve() in SELF:
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for line, rule, what in scan_text(text, allow, deny):
            # Never echo a denylist entry, nor anything in --redact mode.
            shown = "" if args.redact or rule == "denylist" else f" {what}"
            print(f"{f}:{line}: [{rule}]{shown}")
            bad += 1
    if bad:
        print(f"\n{bad} finding(s). Participant data, environment details and secrets must not enter a "
              "public repository. If something sensitive was already committed, stop and tell the human lead.",
              file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
