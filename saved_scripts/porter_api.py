import json, os, uuid, random, datetime
try:
    import requests
    HTTP = "requests"
except Exception:
    requests = None
    import urllib.request as _u
    HTTP = "urllib"

p = mcp_params() or {}
action = p.get("action", "check_exists")
mobile = str(p.get("mobile", ""))
otp = str(p.get("otp", ""))
auth_token = p.get("auth_token", "")

def rand_hex(n):
    return "".join(random.choice("0123456789abcdef") for _ in range(n))

# Session identity: reuse if supplied, else mint fresh (per login on send_otp).
device_id = p.get("device_id") or rand_hex(16)
installation_id = p.get("installation_id") or str(uuid.uuid4())
app_session_id = p.get("app_session_id") or str(uuid.uuid4())
login_id = p.get("login_id") or str(uuid.uuid4())

GW = "https://customerapp-gateway.porter.in"

def headers():
    h = {
        "mobile": mobile, "country": "in", "brand": "porter", "source": "android",
        "version-name": "6.91.0", "custom-app-version-code": "840",
        "preferred-languages": json.dumps({"app_language": "en"}),
        "device_id_v2": device_id,
        "installation-id": installation_id,
        "app-session-id": app_session_id,
        "login-id": login_id,
        "client-request-uuid": str(uuid.uuid4()),
        "host_type": "CAG",
        "content-type": "application/json", "accept": "*/*",
        "user-agent": "com.theporter.android.customerapp/6.91.0 Dalvik/2.1.0 (Linux; U; Android 12; redroid12_x86_64 Build/SP1A.210812.016.C2)",
    }
    if auth_token:
        h["auth-token"] = auth_token
    return h

def do(method, path, body=None):
    url = GW + path if path.startswith("/") else path
    if requests:
        r = requests.request(method, url, headers=headers(), json=body, timeout=30)
        return r.status_code, r.text
    data = json.dumps(body).encode() if body is not None else None
    req = _u.Request(url, data=data, headers=headers(), method=method)
    try:
        resp = _u.urlopen(req, timeout=30)
        return resp.status, resp.read().decode("utf-8", "replace")
    except Exception as e:
        return getattr(e, "code", 0), (getattr(e, "read", lambda: b"")().decode("utf-8", "replace") or str(e))

res = {"action": action, "http": HTTP,
       "session": {"device_id": device_id, "installation_id": installation_id,
                   "app_session_id": app_session_id, "login_id": login_id}}

if action == "send_otp":
    res["status"], res["body"] = do("POST", "/onboarding/customer/resend_otp", {"mobile": mobile})
elif action == "verify_otp":
    body = {"mobile": mobile, "otp": otp, "first_name": None, "last_name": None, "email": None,
            "referral_code": None, "whatsapp_consent": None, "geo_region_id": None, "customer_frequency": None,
            "device_id_v2": device_id, "display_density": "xhdpi", "created_by": "customer",
            "is_google_sso_signup": None, "ip_address": None,
            "agreed_docs": [
                {"doc_type": "TERMS_AND_CONDITIONS", "doc_url": "https://nest-platform-assets.porter.in/Terms_and_Conditions_11_09_2026_70c49c5a27/Terms_and_Conditions_11_09_2026_70c49c5a27.pdf", "created_at": "2026-09-11T06:53:59.030Z", "updated_at": "2026-09-11T06:53:59.030Z"},
                {"doc_type": "PRIVACY_POLICY", "doc_url": "https://nest-platform-assets.porter.in/Privacy_Policy_31_03_2026_906b4a02f0/Privacy_Policy_31_03_2026_906b4a02f0.pdf", "created_at": "2026-03-31T17:25:36.168Z", "updated_at": "2026-03-31T17:25:36.168Z"}
            ]}
    res["status"], res["body"] = do("POST", "/onboarding/customer/validation", body)
elif action == "call":
    res["status"], res["body"] = do(p.get("method", "GET").upper(), p.get("path", "/customers/fetch_customer"), p.get("body"))
else:
    res["status"], res["body"] = do("POST", "/onboarding/customer/check_exists", {"mobile": mobile})

try:
    if requests:
        res["egress"] = requests.get("https://ipinfo.io/json", timeout=15).json()
    else:
        res["egress"] = json.loads(_u.urlopen("https://ipinfo.io/json", timeout=15).read().decode())
except Exception as e:
    res["egress_err"] = str(e)[:120]

reached = bool(res.get("status"))
run_id = "porter_" + datetime.datetime.utcnow().strftime("%Y%m%d%H%M%S%f")
outdir = "/app/datasets/" + run_id
os.makedirs(outdir, exist_ok=True)
artifact = outdir + "/result.json"
with open(artifact, "w") as f:
    json.dump(res, f)

mcp_save({
    "status": "success" if reached else "failed",
    "workflow_complete": True,
    "source_fetched_at": datetime.datetime.utcnow().isoformat() + "Z",
    "records_written": 1 if reached else 0,
    "artifacts": [artifact],
    "scope": {"discovered": 1, "processed": 1 if reached else 0, "failed": 0 if reached else 1},
    "porter_status": res.get("status"),
    "porter_body": (res.get("body") or "")[:1500],
    "session": res["session"],
    "device_id": device_id,
    "installation_id": installation_id,
    "app_session_id": app_session_id,
    "login_id": login_id,
    "egress_ip": (res.get("egress") or {}).get("ip"),
    "egress_org": (res.get("egress") or {}).get("org"),
})
