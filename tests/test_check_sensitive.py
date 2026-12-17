"""The public-repository guard (build spec, Rules for agents > Public repositories)."""
from __future__ import annotations
import subprocess

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
from igi_automaton import check_sensitive as cs

ALLOW = cs.load_allowlist()

# Built at run time so that no real-looking identifier sits in this file.
UNLISTED_PAIR = "P" + "777" + "-UNC" + "778"
V23_ID = "IGI-MP-" + UNLISTED_PAIR + "-DP0000-PF-TUM-HMD-01"


def rules(text, deny=()):
    return [r for _, r, _ in cs.scan_text(text, ALLOW, list(deny))]


def test_unlisted_sample_id_is_found():
    assert "sample-id" in rules(V23_ID)
    assert "sample-id" in rules(V23_ID + "_T-WGS-ONT_SQ00012.bam")


def test_fictional_participants_are_allowed():
    for text in ("IGI-MP-P101-UNC316-DP0000-PF-TUM-HMD-01", "P105 UNC901", "IGI-SY-P106-UNC902-DP0000-PB-BFC-DNA-01"):
        assert rules(text) == []


def test_lone_unc_id_is_found():
    assert rules("participant UNC" + "778") == ["unc-id"]


def test_real_looking_bucket_and_example_bucket():
    assert rules("gs://" + "lab-prod-data/x") == ["gcs-bucket"]
    assert rules("gs://example-igi-data/deliveries/dlv-000042/a.fastq.gz") == []


def test_slack_values():
    assert rules("channel C0" + "8ABCD12EF") == ["slack-id"]
    assert rules("C0EXAMPLE and U0EXAMPLE1") == []
    assert "slack-secret" in rules("xox" + "b-1234567890-abcdefghij")
    assert "slack-secret" in rules("https://hooks.slack.com/" + "services/T000/B000/XXXX")
    assert rules("ALLCAPS WORDS LIKE RECEIVING OR AWAITING") == []


def test_emails_and_service_accounts():
    assert rules("someone@" + "unc.edu") == ["email"]
    assert rules("worker@example-project.iam.gserviceaccount.com") == []
    assert rules("worker@" + "real-proj-123.iam.gserviceaccount.com") == ["sa-email"]
    assert rules("Co-Authored-By: Claude <noreply@anthropic.com>") == []


def test_package_specs_and_git_remotes_are_not_emails():
    assert rules("barcode-detector@3.2.3 and git@github.com:org/repo.git") == []


def test_placeholder_bucket():
    assert rules("uri = gs://bucket/path") == []


def test_private_key():
    assert rules("-----BEGIN " + "PRIVATE KEY-----") == ["private-key"]


def test_denylist_matches_case_insensitively_and_is_never_echoed(tmp_path, capsys, monkeypatch):
    deny = tmp_path / "deny.txt"
    deny.write_text("# real names\nsecret-vendor-co\n")
    monkeypatch.setenv("IGI_SENSITIVE_DENYLIST", str(deny))
    f = tmp_path / "doc.md"
    f.write_text("Uploads from Secret-Vendor-Co arrive daily.\n")
    assert cs.main([str(f)]) == 1
    out = capsys.readouterr().out
    assert "denylist" in out and "secret-vendor" not in out.lower()


def test_redact_hides_matches(tmp_path, capsys):
    f = tmp_path / "doc.md"
    f.write_text(V23_ID + "\n")
    assert cs.main(["--redact", str(f)]) == 1
    out = capsys.readouterr().out
    assert "[sample-id]" in out and UNLISTED_PAIR not in out


def test_this_repository_is_clean(monkeypatch):
    monkeypatch.delenv("IGI_SENSITIVE_DENYLIST", raising=False)
    # Everything git would commit: tracked files plus untracked ones that are not ignored
    # (ignored files, such as local Terraform state pointers, are never pushed).
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                            capture_output=True, text=True, check=True).stdout.split("\0")
    files = [str(ROOT / f) for f in listed if f and (ROOT / f).is_file()]
    assert cs.main(["--redact", *files]) == 0
