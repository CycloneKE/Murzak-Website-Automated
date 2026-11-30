"""Tests for deploy/vps/bin/murzak-webmail-vhost.

No network, no nginx, no docker: commands and DNS are faked, files go to a
temporary directory. Run with
    python deploy/vps/test/webmail_vhost_test.py -v

LABELS copies the shape of the webmail container's labels read from the server on
2026-11-30, with one customer address added.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import unittest

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin"

sys.dont_write_bytecode = True  # keep __pycache__ out of deploy/vps/bin
loader = importlib.machinery.SourceFileLoader("webmail_vhost", str(BIN / "murzak-webmail-vhost"))
spec = importlib.util.spec_from_loader("webmail_vhost", loader)
mod = importlib.util.module_from_spec(spec)
sys.modules["webmail_vhost"] = mod
loader.exec_module(mod)

CONTAINER = "bulwark-abc123"
IPV4 = "203.0.113.10"
IPV6 = "2001:db8::1"
HOST = "webmail.client.co.ke"


def label(index, host, scheme="https"):
    return (f"traefik.http.routers.{scheme}-{index}-abc123-bulwark-91b6.rule="
            f"Host(`{host}`) && PathPrefix(`/`)\n")


def labels(*hosts):
    text = f"coolify.name={CONTAINER}\n"
    text += label(0, "bulwark-abc123.203.0.113.10.sslip.io", "http")
    text += label(1, "webmail.cloud.murzaktech.tech") + label(2, "test.cloud.murzaktech.tech")
    for i, host in enumerate(hosts, start=3):
        text += label(i, host, "http") + label(i, host)
    return text


# Other sites already on the server, including a server_name spread over lines.
OTHER_SITES = """# configuration file /etc/nginx/conf.d/frappe-bench.conf:
server {
    listen 443 ssl;
    server_name
        shop.bench-site.com
        erp.bench-site.com;
}
# configuration file /etc/nginx/sites-enabled/cloud-wildcard:
server {
    listen 80;
    server_name *.cloud.murzaktech.tech;
}
# configuration file /etc/nginx/sites-enabled/mystylecarhire.com:
server {
    listen 443 ssl http2 default_server;
    # server_name commented.out.example;
    server_name www.mystylecarhire.com;
}
# configuration file /etc/nginx/sites-enabled/app-8080.conf:
server { listen 8080; server_name _; }
# configuration file /etc/nginx/sites-enabled/pos-tenants-wildcard:
server { server_name "~^(?<tenant>[a-z0-9-]+)\\.pos\\.murzaktech\\.tech$"; }
"""


class Server:
    """A fake box: containers, DNS, nginx and certbot over a temporary directory."""

    def __init__(self, root):
        self.root = pathlib.Path(root)
        self.paths = mod.Paths(
            sites_enabled=self.root / "sites-enabled",
            letsencrypt_live=self.root / "live",
            webroot=self.root / "webroot",
            state_dir=self.root / "state",
        )
        for p in (self.paths.sites_enabled, self.paths.letsencrypt_live):
            p.mkdir(parents=True)
        self.labels = labels(HOST)
        self.container_ids = ["c0ffee"]
        self.dns = {}
        self.default_dns = {IPV4}
        self.other_sites = OTHER_SITES
        self.commands = []
        self.fail_certbot = False
        self.certbot_busy = False
        self.fail_nginx_test = None  # callable(list of our files' text) -> bool
        self.fail_dump = False
        self.now = 1_000_000.0

    def vhost(self, host=HOST):
        return self.paths.sites_enabled / f"webmail-{host}"

    def ours(self):
        return {p.name: p.read_text(encoding="utf-8") for p in sorted(self.paths.sites_enabled.iterdir())}

    def run(self, cmd, timeout=None):
        self.commands.append(list(cmd))
        if cmd[:2] == ["docker", "ps"]:
            assert f"label=coolify.name={CONTAINER}" in cmd, cmd
            return 0, "".join(i + "\n" for i in self.container_ids)
        if cmd[:2] == ["docker", "inspect"]:
            return 0, self.labels
        if cmd == ["nginx", "-T"]:
            if self.fail_dump:
                return 1, "nginx: [emerg] broken"
            mine = "".join(f"# configuration file {self.paths.sites_enabled}/{n}:\n{t}\n" for n, t in self.ours().items())
            return 0, self.other_sites + mine
        if cmd == ["nginx", "-t"]:
            if self.fail_nginx_test and self.fail_nginx_test(list(self.ours().values())):
                return 1, "nginx: [emerg] test failed"
            return 0, "ok"
        if cmd == ["systemctl", "reload", "nginx"]:
            return 0, ""
        if cmd[:2] == ["certbot", "certonly"]:
            host = cmd[cmd.index("--cert-name") + 1]
            self.served_at_certbot = self.ours().get(f"webmail-{host}", "")
            if self.certbot_busy:
                return 1, "Another instance of Certbot is already running."
            if self.fail_certbot:
                return 1, "Challenge failed for domain " + host
            live = self.paths.letsencrypt_live / host
            live.mkdir(parents=True, exist_ok=True)
            (live / "fullchain.pem").write_text("cert", encoding="utf-8")
            return 0, ""
        if cmd[:2] == ["certbot", "delete"]:
            return 0, ""
        raise AssertionError(f"unexpected command {cmd}")

    def resolve(self, host):
        return set(self.dns.get(host, self.default_dns))

    def main(self, *argv, env=None):
        env = {"MURZAK_WEBMAIL_CONTAINER": CONTAINER, "MURZAK_PUBLIC_IPS": f"{IPV4},{IPV6}"} if env is None else env
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = mod.main(list(argv), env=env, paths=self.paths, run=self.run,
                            resolve=self.resolve, now=lambda: self.now)
        return code, out.getvalue()

    def ran(self, *prefix):
        return [c for c in self.commands if c[:len(prefix)] == list(prefix)]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.box = Server(tmp.name)

    def assert_untouched(self):
        self.assertEqual(self.box.ours(), {})
        self.assertEqual(self.box.ran("certbot"), [])
        self.assertEqual(self.box.ran("systemctl"), [])


class RoutedHosts(unittest.TestCase):
    def test_only_customer_webmail_addresses(self):
        text = labels(HOST, "webmail.shop.example.com", "mail.client.co.ke", "webmail.murzaktech.tech",
                      "webmail.murzaktech.com", "WEBMAIL.Upper.example")
        self.assertEqual(mod.routed_hosts(text),
                         ["webmail.client.co.ke", "webmail.shop.example.com", "webmail.upper.example"])

    def test_hostile_values_are_ignored(self):
        text = "".join(label(1, h) for h in ("webmail.a.com;include /etc/passwd", "webmail.com", "webmail.*.com",
                                              "webmail..com", "webmail.-a.com", "webmail.a.com\n}"))
        self.assertEqual(mod.routed_hosts(text), [])


class Publish(Base):
    def test_new_address_gets_a_certificate_and_an_entry(self):
        code, out = self.box.main()
        self.assertEqual(code, 0, out)
        [certbot] = self.box.ran("certbot", "certonly")
        for flag, value in (("--cert-name", HOST), ("-d", HOST), ("-w", str(self.box.paths.webroot)),
                            ("--deploy-hook", "systemctl reload nginx")):
            self.assertEqual(certbot[certbot.index(flag) + 1], value)
        self.assertIn("--webroot", certbot)
        self.assertIn("--non-interactive", certbot)
        conf = self.box.vhost().read_text(encoding="utf-8")
        self.assertTrue(conf.startswith(mod.MARKER))
        for line in (f"server_name {HOST};", "listen      443 ssl http2;", "listen      [::]:443 ssl http2;",
                     "proxy_pass https://127.0.0.1:7443;", "proxy_ssl_name $host;", "proxy_set_header Host $host;",
                     "location ^~ /.well-known/acme-challenge/"):
            self.assertIn(line, conf)
        self.assertIn(f"{HOST}/fullchain.pem", conf.replace("\\", "/"))
        self.assertNotIn("default_server", conf)
        self.assertEqual(list(self.box.ours()), [f"webmail-{HOST}"])

    def test_the_http_entry_is_live_before_the_certificate_is_asked_for(self):
        self.box.main()
        self.assertIn("listen 80;", self.box.served_at_certbot)
        self.assertNotIn("443", self.box.served_at_certbot)
        names = [" ".join(c[:3]) for c in self.box.commands]
        certbot = next(i for i, n in enumerate(names) if n.startswith("certbot certonly"))
        self.assertIn("nginx -t", names[:certbot])
        self.assertIn("systemctl reload nginx", names[:certbot])

    def test_second_run_changes_nothing(self):
        self.box.main()
        before = self.box.ours()
        self.box.commands.clear()
        code, out = self.box.main()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.box.ours(), before)
        self.assertEqual(self.box.ran("certbot") + self.box.ran("systemctl"), [])

    def test_existing_certificate_is_reused(self):
        live = self.box.paths.letsencrypt_live / HOST
        live.mkdir()
        (live / "fullchain.pem").write_text("cert", encoding="utf-8")
        code, out = self.box.main()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.box.ran("certbot"), [])
        self.assertIn("443 ssl", self.box.vhost().read_text(encoding="utf-8"))

    def test_at_most_five_new_certificates_per_run(self):
        self.box.labels = labels(*(f"webmail.c{i}.example" for i in range(8)))
        code, out = self.box.main()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.box.ran("certbot", "certonly")), 5)
        self.box.main()
        self.assertEqual(len(self.box.ran("certbot", "certonly")), 8)


class Refusals(Base):
    def test_waits_for_dns(self):
        for addresses in (set(), {"198.51.100.7"}, {IPV4, "198.51.100.7"}):
            with self.subTest(addresses=addresses):
                self.box.dns[HOST] = addresses
                code, out = self.box.main()
                self.assertEqual(code, 0, out)
                self.assertIn(HOST, out)
                self.assert_untouched()

    def test_ipv6_is_compared_as_an_address_not_as_text(self):
        self.box.dns[HOST] = {IPV4, "2001:0db8:0000:0000:0000:0000:0000:0001"}
        self.box.main()
        self.assertTrue(self.box.vhost().exists())

    def test_never_takes_over_another_sites_domain(self):
        for host in ("webmail.mystylecarhire.com", "webmail.bench-site.com"):
            with self.subTest(host=host):
                self.box.labels = labels(host)
                code, out = self.box.main()
                self.assertEqual(code, 0, out)
                self.assertIn("another site", out)
                self.assert_untouched()

    def test_a_wildcard_of_another_site_covers_its_names(self):
        self.box.other_sites += "# configuration file /etc/nginx/sites-enabled/x:\nserver { server_name *.wild.example; }\n"
        self.box.labels = labels("webmail.wild.example", "webmail.deep.wild.example")
        self.box.main()
        self.assert_untouched()

    def test_comments_and_regex_names_do_not_block(self):
        self.box.labels = labels("webmail.out.example")
        self.box.main()
        self.assertTrue(self.box.vhost("webmail.out.example").exists())

    def test_a_file_it_did_not_write_is_left_alone(self):
        self.box.vhost().write_text("server { server_name something.else; }\n", encoding="utf-8")
        code, out = self.box.main()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.box.vhost().read_text(encoding="utf-8"), "server { server_name something.else; }\n")
        self.assertEqual(self.box.ran("certbot") + self.box.ran("systemctl"), [])


class Failures(Base):
    def test_failed_certificate_removes_the_entry_and_backs_off(self):
        self.box.fail_certbot = True
        code, out = self.box.main()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.box.ours(), {})
        self.assertEqual(self.box.commands[-1], ["systemctl", "reload", "nginx"])
        self.box.now += 600
        code, out = self.box.main()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.box.ran("certbot")), 1, "no second request within the hour")
        self.box.now += 3600
        self.box.fail_certbot = False
        code, out = self.box.main()
        self.assertEqual(code, 0, out)
        self.assertTrue(self.box.vhost().exists())
        self.assertEqual(json.loads((self.box.paths.state_dir / "failures.json").read_text(encoding="utf-8")), {})

    def test_a_busy_certbot_is_retried_on_the_next_run(self):
        self.box.certbot_busy = True
        code, out = self.box.main()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.box.ours(), {})
        self.box.certbot_busy = False
        code, out = self.box.main()
        self.assertEqual(code, 0, out)
        self.assertTrue(self.box.vhost().exists())

    def test_one_failure_does_not_stop_the_others(self):
        self.box.labels = labels("webmail.a.example", "webmail.b.example")
        self.box.paths.sites_enabled.joinpath("webmail-webmail.a.example").write_text("mine\n", encoding="utf-8")
        code, _ = self.box.main()
        self.assertEqual(code, 1)
        self.assertTrue(self.box.vhost("webmail.b.example").exists())

    def test_rejected_http_entry_is_removed_without_a_reload(self):
        self.box.fail_nginx_test = lambda files: bool(files)
        code, out = self.box.main()
        self.assertEqual(code, 1, out)
        self.assert_untouched()

    def test_rejected_https_entry_restores_the_previous_one(self):
        self.box.fail_nginx_test = lambda files: any("443" in f for f in files)
        code, out = self.box.main()
        self.assertEqual(code, 1, out)
        conf = self.box.vhost().read_text(encoding="utf-8")
        self.assertIn("listen 80;", conf)
        self.assertNotIn("443", conf)

    def test_does_nothing_when_it_cannot_check_other_sites(self):
        self.box.fail_dump = True
        code, out = self.box.main()
        self.assertEqual(code, 1, out)
        self.assertIn("nginx: [emerg] broken", out, "says what nginx objected to")
        self.assert_untouched()

    def test_missing_webmail_container_is_a_failure(self):
        self.box.container_ids = []
        code, out = self.box.main()
        self.assertEqual(code, 1, out)
        self.assertIn(CONTAINER, out)
        self.assert_untouched()

    def test_missing_settings(self):
        for env in ({}, {"MURZAK_WEBMAIL_CONTAINER": CONTAINER}, {"MURZAK_PUBLIC_IPS": IPV4},
                    {"MURZAK_WEBMAIL_CONTAINER": CONTAINER, "MURZAK_PUBLIC_IPS": "not-an-ip"}):
            with self.subTest(env=env):
                code, out = self.box.main(env=env)
                self.assertEqual(code, 2, out)
                self.assertEqual(self.box.commands, [])


class DryRunAndRemove(Base):
    def test_dry_run_changes_nothing(self):
        code, out = self.box.main("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn(f"would publish {HOST}", out)
        self.assert_untouched()
        self.assertFalse(self.box.paths.state_dir.exists())

    def test_dry_run_says_when_there_is_nothing_to_do(self):
        self.box.labels = labels()
        code, out = self.box.main("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("no customer webmail addresses", out)
        self.assertEqual(self.box.main()[1], "", "the timer run stays quiet")

    def test_remove(self):
        self.box.main()
        self.box.commands.clear()
        code, out = self.box.main("--remove", HOST)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.box.ours(), {})
        self.assertEqual(self.box.ran("systemctl"), [["systemctl", "reload", "nginx"]])
        [delete] = self.box.ran("certbot", "delete")
        self.assertEqual(delete[delete.index("--cert-name") + 1], HOST)

    def test_remove_refuses_anything_it_did_not_publish(self):
        self.box.vhost().write_text("someone else's\n", encoding="utf-8")
        for host in (HOST, "webmail.never.example", "../../etc/passwd", "mystylecarhire.com"):
            with self.subTest(host=host):
                code, out = self.box.main("--remove", host)
                self.assertEqual(code, 2, out)
        self.assertTrue(self.box.vhost().exists())
        self.assertEqual(self.box.ran("certbot") + self.box.ran("systemctl"), [])


class ServiceUnit(unittest.TestCase):
    def test_nginx_can_read_a_config_kept_under_home(self):
        # On the server conf.d/frappe-bench.conf links into /home. A unit that
        # hides /home makes `nginx -T` fail on every run (seen 2026-11-30).
        unit = (BIN.parent / "systemd" / "murzak-webmail-vhost.service").read_text(encoding="utf-8")
        settings = [line.split("=", 1) for line in unit.splitlines() if "=" in line and not line.startswith("#")]
        protect = [value.strip().lower() for key, value in settings if key.strip() == "ProtectHome"]
        self.assertIn(protect, ([], ["read-only"], ["false"], ["no"]))
        hidden = [value for key, value in settings if key.strip() in ("InaccessiblePaths", "TemporaryFileSystem")]
        self.assertEqual(hidden, [])


if __name__ == "__main__":
    unittest.main()
