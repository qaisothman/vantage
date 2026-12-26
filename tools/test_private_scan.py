"""The private-data scan. The fake values are put together here, so the scan does not report this file."""
import pytest

from private_scan import private_words, scan_text


@pytest.mark.parametrize("kind, text", [
    ("Anthropic key", "key = " + "sk-" + "ant-api03-" + "a" * 20),
    ("Supabase secret key", "sb_" + "secret_" + "a" * 20),
    ("Supabase publishable key", "sb_" + "publishable_" + "a" * 20),
    ("AWS key", "AKIA" + "A" * 16),
    ("private key", "-----BEGIN OPENSSH " + "PRIVATE KEY-----\n" + "b" * 40),
    ("Supabase project address", "https://" + "q" * 20 + ".supabase.co"),
    ("Supabase project id", "project `" + "q" * 20 + "`"),
    ("home folder path", "/Us" + "ers/someone/code"),
    ("e-mail address", "someone" + "@" + "mail.com"),
    ("Apple team", "DEVELOPMENT_TEAM = " + "AB12CD34EF"),
    ("account number", "account U" + "8" * 8),
    ("server address", "HOST=18" + ".130.4.5"),
])
def test_finds_each_kind_and_its_line(kind, text):
    assert (2, kind) in scan_text("first line\n" + text)


@pytest.mark.parametrize("text", [
    "account U1234567 and DU1234567", "127.0.0.1:4002", "10.0.0.4 or 192.168.1.2", "deploy/setup.sh 1.2.3.4",
    "user@example.com", "sb_publishable_test", "/home/ubuntu/vantage", 'DEVELOPMENT_TEAM = "";', "version 2.10.3",
])
def test_examples_pass(text):
    assert scan_text(text) == []


def test_private_words_come_from_the_ignored_file(tmp_path):
    assert private_words(tmp_path) == []
    (tmp_path / ".private-words").write_text("# comment\n\nJane Doe\n")
    assert scan_text("written by jane doe", private_words(tmp_path)) == [(1, "private word")]
