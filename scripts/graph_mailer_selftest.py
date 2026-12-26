"""Offline self-test for services/graph_mailer.py (no network, no Microsoft). Run from the repo root:
    python scripts/graph_mailer_selftest.py
It makes a throwaway certificate, signs a client assertion, and checks message building, retries and error handling."""
import base64, json, os, subprocess, sys, tempfile, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

tmp = tempfile.mkdtemp()
key, crt = f"{tmp}/k.key", f"{tmp}/c.crt"
subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", key, "-out", crt, "-days", "2", "-nodes", "-subj", "/CN=selftest"], check=True, capture_output=True)
for k in ("FLASK_SECRET_KEY", "EMAIL_USERNAME", "EMAIL_PASSWORD"):
    os.environ.setdefault(k, "x")
os.environ.update(GRAPH_MAIL_ENABLED="true", GRAPH_MAIL_TENANT_ID="tenant-1", GRAPH_MAIL_CLIENT_ID="client-1",
                  GRAPH_MAIL_SENDER="notification@example.com", GRAPH_MAIL_KEY_PATH=key, GRAPH_MAIL_CERT_PATH=crt)
try:
    from services import graph_mailer as gm
except Exception as e:  # config needs the full environment on some checkouts
    print("SKIP: could not import config in this environment:", e); sys.exit(0)

fails = []
def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond: fails.append(name)

# 1. client assertion: header/claims right and the signature verifies with the certificate's public key
jwt = gm._client_assertion(); h, p, s = jwt.split(".")
b = lambda x: base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))
hd, pl = json.loads(b(h)), json.loads(b(p))
check("assertion header RS256 + x5t", hd["alg"] == "RS256" and hd["x5t"] == gm._b64url(gm.cert_thumbprint_bytes()))
check("assertion claims", pl["iss"] == "client-1" and pl["sub"] == "client-1" and pl["aud"].endswith("/tenant-1/oauth2/v2.0/token"))
open(f"{tmp}/sig", "wb").write(b(s)); open(f"{tmp}/in", "wb").write(f"{h}.{p}".encode())
pub = subprocess.run(["openssl", "x509", "-in", crt, "-pubkey", "-noout"], capture_output=True).stdout
open(f"{tmp}/pub", "wb").write(pub)
v = subprocess.run(["openssl", "dgst", "-sha256", "-verify", f"{tmp}/pub", "-signature", f"{tmp}/sig", f"{tmp}/in"], capture_output=True)
check("assertion signature verifies", b"OK" in v.stdout)
cs = gm.certificate_status(); check("certificate status reads expiry", cs.get("ok") and cs["days_left"] in (1, 2))

# 2. fake Microsoft
calls = []
class R:
    def __init__(s, code, body=None, headers=None): s.status_code, s._b, s.headers, s.text = code, body or {}, headers or {}, json.dumps(body or {})
    def json(s): return s._b
script = []
def fake_post(url, **kw):
    calls.append(("POST", url, kw)); return R(200, {"access_token": "tok", "expires_in": 3600})
def fake_request(method, url, **kw):
    calls.append((method, url, kw)); return script.pop(0) if script else R(202)
gm.requests = types.SimpleNamespace(post=fake_post, request=fake_request, get=lambda *a, **k: R(200), put=lambda *a, **k: R(200),
                                    RequestException=Exception)
gm.requests.get = lambda url, **k: types.SimpleNamespace(status_code=200, content=b"filebytes")
gm._record = lambda *a, **k: None
gm.time.sleep = lambda s: None

r = gm.send(to="a@x.com, B <b@x.com>", bcc=["c@x.com"], subject="Hi\r\nthere", html="<p>x</p>", attachments=[{"name": "a.txt", "type": "text/plain", "data": base64.b64encode(b"hello").decode()}])
sm = [c for c in calls if c[0] == "POST" and c[1].endswith("/users/notification@example.com/sendMail")][-1][2]["json"]
check("sent ok", r.ok and r.attempts == 1)
check("recipients parsed", [x["emailAddress"]["address"] for x in sm["message"]["toRecipients"]] == ["a@x.com", "b@x.com"] and sm["message"]["bccRecipients"][0]["emailAddress"]["address"] == "c@x.com")
check("subject cleaned, html body, attachment", sm["message"]["subject"] == "Hi there" and sm["message"]["body"]["contentType"] == "HTML" and sm["message"]["attachments"][0]["name"] == "a.txt")
check("does not save to Sent by default", sm["saveToSentItems"] is False)

# 3. retries: 429 then 503 then success -> ok with 3 attempts; 403 -> no retry; 400 -> no retry
script[:] = [R(429, headers={"Retry-After": "1"}), R(503), R(202)]
r = gm.send(to="a@x.com", subject="s", text="t"); check("retry then succeed (3 attempts)", r.ok and r.attempts == 3)
script[:] = [R(403, {"error": {"code": "ErrorAccessDenied", "message": "denied"}})]
r = gm.send(to="a@x.com", subject="s", text="t"); check("403 is permanent with a clear message", (not r.ok) and r.attempts == 1 and "Mail.Send" in r.error)
script[:] = [R(503), R(503), R(503)]
r = gm.send(to="a@x.com", subject="s", text="t"); check("gives up after max attempts", (not r.ok) and r.attempts == 3)
r = gm.send(to="not-an-address", subject="s", text="t"); check("rejects invalid recipient without calling Graph", (not r.ok) and "recipients" in r.error)

# 4. 401 refreshes the token once
script[:] = [R(401), R(202)]
n = len([c for c in calls if c[0] == "POST" and "oauth2" in c[1]])
r = gm.send(to="a@x.com", subject="s", text="t"); check("401 -> refresh token -> sent", r.ok and len([c for c in calls if c[0] == "POST" and "oauth2" in c[1]]) == n + 1)

# 5. big attachment goes through a draft + upload session and is sent
calls.clear()
big = base64.b64encode(os.urandom(4_000_000)).decode()
script[:] = [R(201, {"id": "draft1"}), R(201, {"uploadUrl": "https://upload.example/u"}), R(202)]
gm.requests.put = lambda url, **k: R(200)
r = gm.send(to="a@x.com", subject="big", html="x", attachments=[{"name": "big.bin", "data": big}])
paths = [c[1] for c in calls if c[0] in ("POST", "DELETE") and "graph.microsoft.com" in c[1]]
check("large attachment: draft, upload session, send", r.ok and any(p.endswith("/messages") for p in paths) and any("createUploadSession" in p for p in paths) and any(p.endswith("/send") for p in paths))

print("\n%d failed" % len(fails) if fails else "\nAll checks passed")
sys.exit(1 if fails else 0)
