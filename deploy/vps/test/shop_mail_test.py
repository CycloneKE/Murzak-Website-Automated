"""Tests for deploy/vps/bin/murzak-shop-mail.

No server and no sudo: the bench is a temp folder, BENCH_USER is the current
user, and sites/../env/bin/python is either a fake that records what it was
given, or the real Python with a stand-in `frappe` module. Run with
    python deploy/vps/test/shop_mail_test.py -v
Set BASH_BIN if the first bash on PATH is not a working one.
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = (pathlib.Path(__file__).resolve().parent.parent / "bin" / "murzak-shop-mail").as_posix()
BASH = os.environ.get("BASH_BIN") or shutil.which("bash")
SITE = "acme.erp.murzaktech.tech"
OTHER = "beta.erp.murzaktech.tech"
PASSWORD = "s3cret-pw"
SENDER_ENV = {
    "SENDER_NAME": "Acme Traders",
    "SENDER_ADDRESS": "accounts@acme.co.ke",
    "SENDER_LOGIN": "accounts@acme.co.ke",
    "SENDER_SMTP_HOST": "mail.example.test",
}
SHARED_CONF = """SHOP_SMTP_HOST=smtp.example.test
SHOP_SMTP_USER=relay-login
SHOP_SMTP_PASSWORD=shared-key-123
SHOP_MAIL_FROM=no-reply@murzaktech.tech
SHOP_MAIL_NAME="Murzak POS"
"""

# Records every call and prints a canned answer.
FAKE_PYTHON = """#!/usr/bin/env bash
cat >/dev/null
{ echo "CALL=$*"; env | grep -E '^(SHOP_|SENDER_|SMTP_PW=)'; } >> "$FAKE_LOG"
[ -z "$FAKE_OUT" ] || printf '%s\\n' "$FAKE_OUT"
exit "${FAKE_RC:-0}"
"""

# Just enough of frappe for the embedded programs; accounts live in
# sites/<site>/accounts.json.
STUB_FRAPPE = """
import json, os
from types import SimpleNamespace

local = SimpleNamespace()
_site = None

def init(site, sites_path):
    global _site
    _site = site
    local.conf = {'db_password': 'db-pw-123'}
    print('a warning frappe printed on stdout')

def connect():
    if os.path.exists(os.path.join(_site, 'broken')):
        raise RuntimeError('Access denied using db-pw-123')
    with open(os.path.join(_site, 'accounts.json')) as f:
        db.rows = json.load(f)

def set_user(user):
    pass

def destroy():
    pass

class Doc:
    def __init__(self, row=None):
        self.__dict__.update(row or {})

    def __getattr__(self, key):
        return None

    def update(self, values):
        self.__dict__.update(values)

    def save(self, ignore_permissions=False):
        # validate() tests the SMTP login of an account that sends; an account
        # seeded with smtp_dead has a password that no longer works.
        if self.smtp_server == 'reject.test' or (self.smtp_dead and self.enable_outgoing):
            raise RuntimeError('SMTP login failed with ' + (self.password or 'its stored password'))
        self.name = self.email_account_name
        db.rows[self.name] = {k: v for k, v in self.__dict__.items() if k != 'password'}
        # EmailAccount.on_update -> there_must_be_only_one_default(): every other
        # default outgoing account is loaded, un-defaulted and saved again.
        if self.default_outgoing:
            for other in [r for n, r in db.rows.items() if n != self.name and r.get('default_outgoing')]:
                doc = Doc(dict(other))
                doc.default_outgoing = 0
                doc.save()

def get_doc(doctype, name):
    return Doc(dict(db.rows[name]))

def new_doc(doctype):
    return Doc()

class DB:
    rows = {}

    def exists(self, doctype, name):
        return name if name in self.rows else None

    def get_value(self, doctype, filters, fields, as_dict=False):
        for row in self.rows.values():
            if all(row.get(k) == v for k, v in filters.items()):
                return {f: row.get(f) for f in fields}
        return None

    def set_value(self, doctype, name, values):
        self.rows[name].update(values)

    def commit(self):
        with open(os.path.join(_site, 'accounts.json'), 'w') as f:
            json.dump(self.rows, f)

    def rollback(self):
        with open(os.path.join(_site, 'accounts.json')) as f:
            self.rows = json.load(f)

db = DB()
"""


# Like sudo, drops our variables unless --preserve-env names them.
FAKE_SUDO = """#!/usr/bin/env bash
user="$2"; shift 2
keep=""
case "$1" in --preserve-env=*) keep="${1#*=}"; shift ;; esac
echo "user=$user keep=$keep" >> "$SUDO_LOG"
for v in $(compgen -e); do
  case "$v" in SHOP_*|SENDER_*|SMTP_*) [[ ",$keep," == *",$v,"* ]] || unset "$v" ;; esac
done
exec "$@"
"""


def account(name, email, default=0, outgoing=1):
    return {"name": name, "email_account_name": name, "email_id": email,
            "enable_outgoing": outgoing, "default_outgoing": default}


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())  # LF endings, also on Windows
    path.chmod(0o755)


class Harness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.user = subprocess.run([BASH, "-c", "id -un"], capture_output=True, check=True).stdout.decode().strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.bench = self.tmp / "bench"
        for site in (SITE, OTHER):
            (self.bench / "sites" / site).mkdir(parents=True)
        self.log = self.tmp / "fake.log"
        write(self.bench / "env" / "bin" / "python", FAKE_PYTHON)

    def run_script(self, *args, env=None, stdin=""):
        full = {k: v for k, v in os.environ.items() if not k.startswith(("SHOP_", "SENDER_", "FAKE_"))}
        full.update({
            "HOME": self.tmp.as_posix(),
            "BENCH_DIR": self.bench.as_posix(),
            "BENCH_USER": self.user,
            "MURZAK_SHOP_MAIL_ENV": (self.tmp / "no-such.env").as_posix(),
            "FAKE_LOG": self.log.as_posix(),
            "FAKE_OUT": "",
        })
        full.update(env or {})
        r = subprocess.run([BASH, SCRIPT, *args], env=full, input=stdin.encode(),
                           capture_output=True, timeout=60)
        r.stdout, r.stderr = r.stdout.decode(), r.stderr.decode()
        return r

    def fake_log(self):
        if not self.log.exists():
            return {}
        return dict(line.split("=", 1) for line in self.log.read_text().splitlines() if "=" in line)

    def shared_env(self):
        """A shop-mail.env, plus a `stat` that calls it mode 600 (Windows cannot)."""
        write(self.tmp / "shop-mail.env", SHARED_CONF)
        write(self.tmp / "fakebin" / "stat", "#!/usr/bin/env bash\necho 600\n")
        return {"MURZAK_SHOP_MAIL_ENV": (self.tmp / "shop-mail.env").as_posix(),
                "PATH": str(self.tmp / "fakebin") + os.pathsep + os.environ["PATH"]}


class ShellTest(Harness):
    def test_status_needs_no_shared_config(self):
        r = self.run_script("--status", SITE, env={
            "MURZAK_SHOP_MAIL_ENV": "/nonexistent",
            "FAKE_OUT": json.dumps({"site": SITE, "default": None})})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.splitlines()[-1])["site"], SITE)

    def test_status_uses_one_bench_process_and_keeps_stdout_clean(self):
        lines = [json.dumps({"site": s, "default": None}) for s in (SITE, OTHER)]
        r = self.run_script("--status", SITE, OTHER, env={
            "FAKE_OUT": "\n".join(["UserWarning: noisy", *lines, "more noise"])})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), lines)
        self.assertIn("UserWarning: noisy", r.stderr)
        self.assertEqual(self.log.read_text().count("CALL="), 1)

    def test_status_still_gives_a_line_per_site_when_the_bench_dies(self):
        first = json.dumps({"site": SITE, "default": None})
        r = self.run_script("--status", SITE, OTHER, "Bad Site", env={"FAKE_OUT": first, "FAKE_RC": "137"})
        self.assertEqual(r.returncode, 1)
        got = [json.loads(line) for line in r.stdout.splitlines()]
        self.assertEqual([g["site"] for g in got], [SITE, OTHER, "Bad Site"])
        self.assertIn("error", got[1])
        self.assertIn("error", got[2])

    def test_sender_passes_password_on_stdin_only(self):
        r = self.run_script("--sender", SITE, env=SENDER_ENV, stdin=PASSWORD + "\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertNotIn(PASSWORD, r.stderr)
        got = self.fake_log()
        self.assertEqual(got["SMTP_PW"], PASSWORD)
        self.assertEqual([k for k, v in got.items() if PASSWORD in v], ["SMTP_PW"])
        self.assertEqual(got["SHOP_SITE"], SITE)
        self.assertEqual(got["SHOP_MAIL_NAME"], "Acme Traders")
        self.assertEqual(got["SHOP_MAIL_FROM"], "accounts@acme.co.ke")
        self.assertEqual(got["SHOP_SMTP_USER"], "accounts@acme.co.ke")
        self.assertEqual(got["SHOP_SMTP_HOST"], "mail.example.test")
        self.assertEqual((got["SHOP_SMTP_PORT"], got["SHOP_SMTP_SECURITY"]), ("465", "ssl"))

    def test_sender_other_port_defaults_to_starttls(self):
        r = self.run_script("--sender", SITE, env={**SENDER_ENV, "SENDER_SMTP_PORT": "587"}, stdin="x\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.fake_log()["SHOP_SMTP_SECURITY"], "starttls")

    def test_sender_refuses_missing_field_or_password(self):
        for field in SENDER_ENV:
            r = self.run_script("--sender", SITE, env={**SENDER_ENV, field: ""}, stdin="x\n")
            self.assertEqual(r.returncode, 2, field)
        self.assertEqual(self.run_script("--sender", SITE, env=SENDER_ENV, stdin="").returncode, 2)
        self.assertEqual(self.run_script("--sender", SITE, env=SENDER_ENV, stdin="\n").returncode, 2)
        self.assertEqual(self.fake_log(), {})

    def test_sender_refuses_bad_port_security_or_site_count(self):
        for bad in ({"SENDER_SMTP_PORT": "46x"}, {"SENDER_SMTP_SECURITY": "none"}):
            r = self.run_script("--sender", SITE, env={**SENDER_ENV, **bad}, stdin="x\n")
            self.assertEqual(r.returncode, 2, bad)
        self.assertEqual(self.run_script("--sender", SITE, OTHER, env=SENDER_ENV, stdin="x\n").returncode, 2)
        self.assertEqual(self.fake_log(), {})

    def test_writing_modes_refuse_bad_or_missing_site(self):
        for site in ("Bad_Site", "ghost.erp.murzaktech.tech"):
            r = self.run_script("--sender", site, env=SENDER_ENV, stdin="x\n")
            self.assertEqual(r.returncode, 2, site)
            self.assertEqual(self.run_script(SITE, site, env=self.shared_env()).returncode, 2, site)
        self.assertEqual(self.fake_log(), {})

    def test_name_taken_by_other_address_exits_2(self):
        r = self.run_script("--sender", SITE, stdin="x\n",
                            env={**SENDER_ENV, "FAKE_OUT": '{"state": "name_taken"}'})
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(r.stdout, "")

    def test_shared_mode_without_config_still_exits_3(self):
        self.assertEqual(self.run_script(SITE).returncode, 3)

    def test_shared_mode_uses_the_config(self):
        r = self.run_script(SITE, OTHER, env=self.shared_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "")
        got = self.fake_log()
        self.assertEqual(got["SMTP_PW"], "shared-key-123")
        self.assertEqual([k for k, v in got.items() if "shared-key-123" in v], ["SMTP_PW"])
        self.assertEqual(got["SHOP_MAIL_NAME"], "Murzak POS")
        self.assertEqual((got["SHOP_SMTP_PORT"], got["SHOP_SMTP_SECURITY"]), ("587", "starttls"))
        self.assertEqual(got["SHOP_REFUSE_TAKEN_NAME"], "")
        self.assertEqual(got["SHOP_RETIRE_ACCOUNT"], "")
        self.assertEqual(self.log.read_text().count("CALL="), 2)


class FrappeProgramTest(Harness):
    """Runs the Python embedded in the script against the stand-in frappe."""

    def setUp(self):
        super().setUp()
        write(self.tmp / "stub" / "frappe.py", STUB_FRAPPE)
        write(self.bench / "env" / "bin" / "python",
              '#!/usr/bin/env bash\nexec "%s" -B "$@"\n' % pathlib.Path(sys.executable).as_posix())
        self.stub = {"PYTHONPATH": (self.tmp / "stub").as_posix()}

    def seed(self, site, *accounts):
        path = self.bench / "sites" / site / "accounts.json"
        path.write_text(json.dumps({a["name"]: a for a in accounts}))

    def accounts(self, site=SITE):
        return json.loads((self.bench / "sites" / site / "accounts.json").read_text())

    def sender(self, **extra):
        return self.run_script("--sender", SITE, env={**self.stub, **SENDER_ENV, **extra}, stdin=PASSWORD + "\n")

    def test_status_reports_every_site(self):
        self.seed(SITE, account("Off", "off@x.test", default=1, outgoing=0),
                  account("Murzak POS", "no-reply@murzaktech.tech", default=1))
        self.seed(OTHER, account("Spare", "spare@x.test"))
        broken = "broken.erp.murzaktech.tech"
        (self.bench / "sites" / broken).mkdir()
        (self.bench / "sites" / broken / "broken").touch()
        sites = ["Bad_Site", SITE, "ghost.erp.murzaktech.tech", broken, OTHER]
        r = self.run_script("--status", *sites, env=self.stub)
        self.assertEqual(r.returncode, 1, r.stderr)
        got = [json.loads(line) for line in r.stdout.splitlines()]
        self.assertEqual([g["site"] for g in got], sites)
        self.assertEqual(got[1], {"site": SITE, "default": {"name": "Murzak POS", "emailId": "no-reply@murzaktech.tech"}})
        self.assertEqual(got[4], {"site": OTHER, "default": None})
        for i in (0, 2, 3):
            self.assertIn("error", got[i])
        self.assertIn("Access denied", got[3]["error"])
        self.assertNotIn("db-pw-123", r.stdout + r.stderr)

    def test_status_exits_0_when_all_sites_answer(self):
        self.seed(SITE)
        r = self.run_script("--status", SITE, env=self.stub)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([json.loads(line) for line in r.stdout.splitlines()], [{"site": SITE, "default": None}])

    def test_sender_saves_and_retires_only_the_named_account(self):
        shared = account("Murzak POS", "no-reply@murzaktech.tech", default=1)
        mine = account("My Gmail", "me@gmail.com")
        self.seed(SITE, shared, mine)
        r = self.sender(SENDER_RETIRE_ACCOUNT="Murzak POS")
        self.assertEqual(r.returncode, 0, r.stderr)
        got = self.accounts()
        self.assertEqual(got["Acme Traders"]["email_id"], "accounts@acme.co.ke")
        self.assertEqual((got["Acme Traders"]["enable_outgoing"], got["Acme Traders"]["default_outgoing"]), (1, 1))
        self.assertEqual(got["Murzak POS"], {**shared, "enable_outgoing": 0, "default_outgoing": 0})
        self.assertEqual(got["My Gmail"], mine)

    def test_sender_never_retires_the_account_it_just_saved(self):
        self.seed(SITE)
        r = self.sender(SENDER_RETIRE_ACCOUNT="Acme Traders")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.accounts()["Acme Traders"]["enable_outgoing"], 1)

    def test_sender_ignores_a_retire_account_that_is_gone(self):
        self.seed(SITE)
        r = self.sender(SENDER_RETIRE_ACCOUNT="Long Gone")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(list(self.accounts()), ["Acme Traders"])

    def test_sender_leaves_a_same_named_account_with_another_address(self):
        before = [account("Acme Traders", "owner@gmail.com", default=1),
                  account("Murzak POS", "no-reply@murzaktech.tech")]
        self.seed(SITE, *before)
        r = self.sender(SENDER_RETIRE_ACCOUNT="Murzak POS")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(self.accounts(), {a["name"]: a for a in before})

    def test_sender_updates_its_own_account_in_place(self):
        self.seed(SITE, account("Acme Traders", "Accounts@Acme.co.ke"))
        r = self.sender()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.accounts()["Acme Traders"]["smtp_server"], "mail.example.test")

    def test_shared_mode_updates_its_account_when_the_address_changes(self):
        self.seed(SITE, account("Murzak POS", "old@murzaktech.tech", default=1))
        r = self.run_script(SITE, env={**self.stub, **self.shared_env()})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.accounts()["Murzak POS"]["email_id"], "no-reply@murzaktech.tech")

    def test_shared_mode_can_retire_an_account(self):
        self.seed(SITE, account("Acme Traders", "accounts@acme.co.ke", default=1))
        r = self.run_script(SITE, env={**self.stub, **self.shared_env(), "SENDER_RETIRE_ACCOUNT": "Acme Traders"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.accounts()["Acme Traders"]["enable_outgoing"], 0)
        self.assertEqual(self.accounts()["Murzak POS"]["default_outgoing"], 1)

    def test_a_retired_account_whose_password_is_dead_does_not_block_the_save(self):
        """Finding I1: Frappe saves every other default account again when a default
        one is saved, testing its SMTP login. The account being retired is taken out
        of that first, so a dead password on it cannot fail the write."""
        dead = {**account("Acme Traders", "accounts@acme.co.ke", default=1), "smtp_dead": 1}
        mine = account("My Gmail", "me@gmail.com")
        for mode in ("shared", "sender"):
            with self.subTest(mode=mode):
                self.seed(SITE, dead, mine)
                if mode == "shared":
                    r = self.run_script(SITE, env={**self.stub, **self.shared_env(),
                                                   "SENDER_RETIRE_ACCOUNT": "Acme Traders"})
                    new = "Murzak POS"
                else:
                    r = self.sender(SENDER_NAME="Acme Ltd", SENDER_RETIRE_ACCOUNT="Acme Traders")
                    new = "Acme Ltd"
                self.assertEqual(r.returncode, 0, r.stderr)
                got = self.accounts()
                self.assertEqual(got["Acme Traders"], {**dead, "enable_outgoing": 0, "default_outgoing": 0})
                self.assertEqual((got[new]["enable_outgoing"], got[new]["default_outgoing"]), (1, 1))
                self.assertEqual(got["My Gmail"], mine)

    def test_only_the_named_account_is_taken_out_and_a_failed_save_keeps_it(self):
        """Another default account is left to Frappe: if its login fails, the write
        fails and the retired account's change is rolled back with it."""
        retiring = account("Acme Traders", "accounts@acme.co.ke", default=1)
        other = {**account("Other", "other@x.test", default=1), "smtp_dead": 1}
        self.seed(SITE, retiring, other)
        r = self.run_script(SITE, env={**self.stub, **self.shared_env(),
                                       "SENDER_RETIRE_ACCOUNT": "Acme Traders"})
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(self.accounts(), {"Acme Traders": retiring, "Other": other})

    def test_rejected_sender_exits_1_keeps_the_old_account_and_hides_the_password(self):
        shared = account("Murzak POS", "no-reply@murzaktech.tech", default=1)
        self.seed(SITE, shared)
        awkward = "p*w[1]/&$x?"  # the scrub must treat it as text, not a pattern
        env = {**self.stub, **SENDER_ENV, "SENDER_SMTP_HOST": "reject.test",
               "SENDER_RETIRE_ACCOUNT": "Murzak POS"}
        r = self.run_script("--sender", SITE, env=env, stdin=awkward + "\n")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertIn("SMTP login failed with ***", r.stderr)
        self.assertNotIn(awkward, r.stderr)
        self.assertEqual(self.accounts(), {"Murzak POS": shared})

    def test_through_sudo_the_preserved_variables_are_enough(self):
        write(self.tmp / "fakebin" / "sudo", FAKE_SUDO)
        sudo_log = self.tmp / "sudo.log"
        env = {**self.stub, "BENCH_USER": "someone-else", "SUDO_LOG": sudo_log.as_posix(),
               "PATH": str(self.tmp / "fakebin") + os.pathsep + os.environ["PATH"]}
        self.seed(SITE, account("Acme Traders", "owner@gmail.com"), account("Murzak POS", "n@x.test", default=1))
        self.seed(OTHER, account("Murzak POS", "n@x.test", default=1))

        r = self.run_script("--sender", SITE, env={**env, **SENDER_ENV}, stdin="x\n")
        self.assertEqual(r.returncode, 2, r.stderr)
        r = self.run_script("--sender", OTHER, stdin="x\n",
                            env={**env, **SENDER_ENV, "SENDER_RETIRE_ACCOUNT": "Murzak POS"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.accounts(OTHER)["Murzak POS"]["enable_outgoing"], 0)

        sudo_log.unlink()
        r = self.run_script("--status", SITE, OTHER, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(r.stdout.splitlines()), 2)
        self.assertEqual(sudo_log.read_text().splitlines(), ["user=someone-else keep="])


if __name__ == "__main__":
    unittest.main()
