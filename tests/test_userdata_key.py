"""template/v2v-userdata-key: SSH keys from the kernel command line (iPXE boots) and user-data."""
import base64
import importlib.machinery
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "..", "template", "v2v-userdata-key")


def load():
    loader = importlib.machinery.SourceFileLoader("v2v_userdata_key", PATH)
    spec = importlib.util.spec_from_loader("v2v_userdata_key", loader)
    mod = importlib.util.module_from_spec(spec)
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True   # no __pycache__ in template/
    try:
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = keep
    return mod


ED = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq0l1Bq7v8r3w2YVv0yJm4nGQyq5o3vYb9J8m4yJm4n v2v@appliance"
RSA = "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC7 other"


def b64(text, urlsafe=False, pad=True):
    enc = (base64.urlsafe_b64encode if urlsafe else base64.b64encode)(text.encode()).decode()
    return enc if pad else enc.rstrip("=")


def test_cmdline_key_standard_base64():
    m = load()
    line = f"BOOT_IMAGE=vmlinuz rdinit=/init v2v.authorized_keys={b64(ED)} console=ttyS0"
    assert m.cmdline_keys(line) == [ED]


def test_cmdline_keys_urlsafe_unpadded_quoted_and_several():
    m = load()
    two = ED + "\n" + RSA + "\n# a comment\n\n"
    enc = b64(two, urlsafe=True, pad=False)
    assert m.cmdline_keys(f'quiet v2v.authorized_keys="{enc}"') == [ED, RSA]


def test_cmdline_without_keys_or_bad_base64(capsys):
    m = load()
    assert m.cmdline_keys("rdinit=/init console=ttyS0") == []
    assert m.cmdline_keys("v2v.authorized_keys=%%%not-base64%%%") == []
    assert "not base64" in capsys.readouterr().err
    assert m.cmdline_keys(f"v2v.authorized_keys={b64('just text, no key')}") == []


def test_user_data_keys_unchanged():
    m = load()
    ud = f"#cloud-config\nssh_authorized_keys:\n  - {ED}\n  - '{RSA}'\nruncmd: []\n"
    assert m.keys(ud) == [ED, RSA]
