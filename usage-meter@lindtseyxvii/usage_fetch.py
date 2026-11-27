#!/usr/bin/env python3
"""Fetch Claude, Codex, CommandCode, AGY, Mistral and Token Harbor usage as JSON.

Uses the same endpoints the official CLIs use for their own /usage and /status
displays. Tokens are read from the CLIs' local login files and only sent to
the provider that issued them. On failure the last good values are returned
with "stale": true so the panel keeps showing something useful.
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

HOME = os.path.expanduser("~")
CACHE_DIR = os.path.join(HOME, ".cache", "usage-meter")
CACHE_FILE = os.path.join(CACHE_DIR, "last.json")
TIMEOUT = 15

OMP_BIN = os.path.join(HOME, ".local", "bin", "omp")


def http_json(url, headers, retries=1, data=None):
    req = urllib.request.Request(url, headers=headers, data=data)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.load(r)
    except urllib.error.HTTPError:
        raise
    except (urllib.error.URLError, TimeoutError):
        if retries <= 0:
            raise
        time.sleep(2)
        return http_json(url, headers, retries - 1, data)


def iso_to_epoch(s):
    if not s:
        return None
    # Go timestamps carry nanoseconds; Python only parses up to microseconds.
    s = re.sub(r"(\.\d{6})\d+", r"\1", s.replace("Z", "+00:00"))
    return int(datetime.fromisoformat(s).timestamp())


def window(pct, resets_at):
    return {"pct": round(float(pct or 0), 1), "resets_at": resets_at}


PLAN_NAMES = {"free": "Free", "plus": "Plus", "pro": "Pro", "max": "Max", "team": "Team",
              "business": "Business", "enterprise": "Enterprise", "edu": "Edu"}


def plan_label(raw):
    if not raw:
        return None
    return PLAN_NAMES.get(raw.lower(), raw.replace("_", " ").title())


def jwt_email(token):
    """The "email" claim of a login's id_token (read locally, not verified)."""
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("email")
    except (AttributeError, IndexError, ValueError):
        return None


def claude_account():
    try:
        with open(os.path.join(HOME, ".claude.json")) as f:
            return (json.load(f).get("oauthAccount") or {}).get("emailAddress")
    except (OSError, ValueError):
        return None


def omp_payload(provider):
    """omp's full usage response for one provider."""
    out = subprocess.run([OMP_BIN, "usage", "--json", "--provider", provider],
                         capture_output=True, text=True, timeout=TIMEOUT, check=True).stdout
    return json.loads(out)


def omp_reports(provider):
    """omp's usage reports for one provider; omp keeps its own logins' tokens fresh."""
    return omp_payload(provider).get("reports") or []


def credit_groups(live, total):
    """Resets as [{count, expires_at}], earliest expiry first; resets without a date come last."""
    groups = {}
    for n, end in live:
        if end:
            groups[end] = groups.get(end, 0) + n
    out = [{"count": n, "expires_at": end} for end, n in sorted(groups.items())]
    rest = total - sum(groups.values())
    return out + ([{"count": rest, "expires_at": None}] if rest > 0 else [])


def reset_credits(report):
    """omp's saved full-limit resets for one login: how many, when the first expires, and each expiry."""
    rc = report.get("resetCredits")
    if rc is None:
        return None
    expiries = [iso_to_epoch(c["expiresAt"]) for c in rc.get("credits") or []
                if c.get("status") == "available" and c.get("expiresAt")]
    count = int(rc.get("availableCount") or 0)
    return {"count": count, "expires_at": min(expiries) if expiries else None,
            "groups": credit_groups([(1, e) for e in expiries], count)}


def claude_reset_credits(ce):
    """Saved full-limit resets from the usage endpoint's `cedar_ember` block (Claude Code's login)."""
    if not isinstance(ce, dict):
        return None
    now = time.time()
    live = [(g.get("resets_left") or 0, iso_to_epoch(g.get("ends_at"))) for g in ce.get("grants") or []]
    live = [(n, end) for n, end in live if n > 0 and not (end and end <= now)]
    ends = [end for _, end in live if end]
    count = sum(n for n, _ in live)
    return {"count": count, "expires_at": min(ends) if ends else None, "groups": credit_groups(live, count)}


def omp_token(provider, account_id):
    """The access token omp keeps for one login (refreshed by the `omp usage` run just before)."""
    import sqlite3
    db = sqlite3.connect("file:%s?mode=ro" % os.path.join(HOME, ".omp", "agent", "agent.db"), uri=True)
    try:
        rows = db.execute("SELECT data FROM auth_credentials WHERE provider = ? AND disabled_cause IS NULL",
                          (provider,)).fetchall()
    finally:
        db.close()
    for (data,) in rows:
        d = json.loads(data)
        if d.get("accountId") == account_id and d.get("access"):
            return d["access"]
    raise LookupError("no omp token for this account")


def codex_subscription(token, account_id):
    """When the ChatGPT plan's current period ends and whether it renews then."""
    d = http_json("https://chatgpt.com/backend-api/subscriptions?account_id=" + account_id,
                  {"Authorization": "Bearer " + token, "ChatGPT-Account-Id": account_id,
                   "User-Agent": "usage-meter/1.0"})
    ends = iso_to_epoch(d.get("active_until"))
    if not ends:
        return None  # free plan: nothing ends
    cancels = (d.get("entitlement") or {}).get("cancels_at")
    return {"ends_at": ends, "renews": bool(d.get("will_renew")) and not cancels}


def fetch_claude():
    """Claude Code's login (if it works) plus every Claude account logged in to omp."""
    accounts, cli, err = [], None, None
    try:
        with open(os.path.join(HOME, ".claude", ".credentials.json")) as f:
            creds = json.load(f)["claudeAiOauth"]
        plan = plan_label(creds.get("subscriptionType"))
        # Max comes in 5x / 20x variants, only visible in the rate-limit tier name.
        mult = re.search(r"(\d+x)", creds.get("rateLimitTier") or "")
        if plan == "Max" and mult:
            plan += " " + mult[1]
        d = http_json(
            "https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1",
            {
                "Authorization": "Bearer " + creds["accessToken"],
                "anthropic-beta": "oauth-2025-04-20",
                # ponytail: reset grants are only reported to the Claude Code CLI surface; bump if the API starts rejecting this version
                "User-Agent": "claude-cli/2.1.330 (external, cli)",
            },
        )
        fh, wk = d.get("five_hour") or {}, d.get("seven_day") or {}
        cli = {
            "plan": plan,
            "account": claude_account(),
            "five_hour": window(fh.get("utilization"), iso_to_epoch(fh.get("resets_at"))),
            "weekly": window(wk.get("utilization"), iso_to_epoch(wk.get("resets_at"))),
        }
        credits = claude_reset_credits(d.get("cedar_ember"))
        if credits is not None:
            cli["reset_credits"] = credits
        accounts.append(dict(cli, account="%s (Claude Code)" % cli["account"] if cli["account"] else "Claude Code"))
    except FileNotFoundError:
        pass  # Claude Code not logged in; omp may still have accounts
    except Exception as e:
        err = "Claude Code: " + describe(e)
    try:
        accounts += omp_accounts("anthropic", cli=accounts[0] if cli else None, cli_email=cli and cli["account"])
    except FileNotFoundError:
        pass  # omp not installed
    except Exception as e:
        err = "omp accounts: " + describe(e)
    usable = [a for a in accounts if "five_hour" in a]
    if not usable:
        raise RuntimeError(err) if err else FileNotFoundError("no Claude login")
    best = accounts[0] if cli else min(usable, key=lambda a: max(a["five_hour"]["pct"], a["weekly"]["pct"]))
    out = {k: best[k] for k in ("plan", "account", "five_hour", "weekly", "reset_credits") if k in best}
    if cli:
        out["account"] = cli["account"]
    if err:
        out["error"] = err
    if len(accounts) > 1:
        out["accounts"] = accounts
    return out


def omp_accounts(provider, cli=None, cli_email=None):
    """omp's logins for a 5h/7d provider as account entries.

    The login with `cli_email` is the CLI's own and already shown as `cli`;
    only its omp-reported reset credits are copied onto that entry.
    """
    accounts = []
    for r in omp_reports(provider):
        meta = r.get("metadata") or {}
        credits = reset_credits(r)
        if meta.get("email") and meta.get("email") == cli_email:
            if cli is not None and credits is not None:
                cli["reset_credits"] = credits
            continue
        acct = {"account": "%s (omp)" % (meta.get("email") or "?"),
                "plan": plan_label(meta.get("planType") or meta.get("subscriptionPlan"))}
        if credits is not None:
            acct["reset_credits"] = credits
        if provider == "openai-codex" and meta.get("accountId"):
            try:
                acct["subscription"] = codex_subscription(omp_token(provider, meta["accountId"]), meta["accountId"])
            except Exception as e:
                acct["error"] = "subscription: " + describe(e)
        for lim in r.get("limits") or []:
            # scope.tier marks a model/tier-specific sublimit; the generic
            # 5h/weekly summaries must use the shared quota, not the last sublimit
            if (lim.get("scope") or {}).get("tier"):
                continue
            key = {"5h": "five_hour", "7d": "weekly"}.get((lim.get("window") or {}).get("id"))
            resets = (lim.get("window") or {}).get("resetsAt")
            if key:
                acct[key] = window(float((lim.get("amount") or {}).get("usedFraction") or 0) * 100,
                                   resets // 1000 if resets else None)
        if "five_hour" not in acct or "weekly" not in acct:
            acct["error"] = "no usage reported"
        accounts.append(acct)
    return accounts


def fetch_codex():
    """The Codex CLI's login (if any) plus every ChatGPT account logged in to omp."""
    accounts, cli, err = [], None, None
    try:
        with open(os.path.join(HOME, ".codex", "auth.json")) as f:
            tokens = json.load(f)["tokens"]
        headers = {
            "Authorization": "Bearer " + tokens["access_token"],
            "ChatGPT-Account-Id": tokens["account_id"],
            "User-Agent": "usage-meter/1.0",
        }
        d = http_json("https://chatgpt.com/backend-api/wham/usage", headers)
        rl = d.get("rate_limit") or {}
        p, s = rl.get("primary_window") or {}, rl.get("secondary_window") or {}
        cli = {
            "plan": plan_label(d.get("plan_type")),
            "account": jwt_email(tokens.get("id_token")),
            "five_hour": window(p.get("used_percent"), p.get("reset_at")),
            "weekly": window(s.get("used_percent"), s.get("reset_at")),
        }
        try:
            cli["subscription"] = codex_subscription(tokens["access_token"], tokens["account_id"])
        except Exception as e:
            err = "Codex CLI subscription: " + describe(e)
        accounts.append(dict(cli, account="%s (Codex CLI)" % cli["account"] if cli["account"] else "Codex CLI"))
    except FileNotFoundError:
        pass  # Codex CLI not logged in; omp may still have accounts
    except Exception as e:
        err = "Codex CLI: " + describe(e)
    try:
        accounts += omp_accounts("openai-codex", cli=accounts[0] if cli else None, cli_email=cli and cli["account"])
    except FileNotFoundError:
        pass  # omp not installed
    except Exception as e:
        err = "omp accounts: " + describe(e)
    usable = [a for a in accounts if "five_hour" in a]
    if not usable:
        raise RuntimeError(err) if err else FileNotFoundError("no Codex login")
    # The panel shows the CLI login, else the omp account with the most headroom.
    best = accounts[0] if cli else min(usable, key=lambda a: max(a["five_hour"]["pct"], a["weekly"]["pct"]))
    out = {k: best[k] for k in ("plan", "account", "five_hour", "weekly", "reset_credits", "subscription") if k in best}
    if cli:
        out["account"] = cli["account"]
    if err or (best.get("error") and len(accounts) == 1):
        out["error"] = err or best["error"]
    if len(accounts) > 1:
        out["accounts"] = accounts
    return out


def fetch_commandcode():
    """Every CommandCode account logged in to omp."""
    accounts = []
    for r in omp_reports("commandcode"):
        meta = r.get("metadata") or {}
        acct = {"account": meta.get("email") or meta.get("accountId") or "?"}
        for lim in r.get("limits") or []:
            wid = (lim.get("window") or {}).get("id") or (lim.get("scope") or {}).get("windowId")
            amt = lim.get("amount") or {}
            key = {"5h": "five_hour", "7d": "weekly"}.get(wid)
            if key:
                resets = (lim.get("window") or {}).get("resetsAt")
                w = window(float(amt.get("usedFraction") or 0) * 100, resets // 1000 if resets else None)
                for f in ("used", "limit", "unit"):
                    if f in amt:
                        w[f] = amt[f]
                acct[key] = w
            elif wid == "balance":
                rem = amt.get("remaining")
                if rem is not None:
                    resets = (lim.get("window") or {}).get("resetsAt")
                    bal = {"remaining": rem, "unit": amt.get("unit") or "credits"}
                    if resets:
                        bal["resets_at"] = resets // 1000
                    acct["balance"] = bal
        if "five_hour" not in acct or "weekly" not in acct:
            acct["error"] = "no usage reported"
        accounts.append(acct)
    usable = [a for a in accounts if "five_hour" in a and "weekly" in a]
    if not usable:
        raise FileNotFoundError("no CommandCode accounts in omp")
    best = min(usable, key=lambda a: max(a["five_hour"]["pct"], a["weekly"]["pct"]))
    out = {k: best[k] for k in ("account", "five_hour", "weekly", "balance") if k in best}
    if len(accounts) > 1:
        out["accounts"] = accounts
    return out


def fetch_mistral():
    payload = omp_payload("mistral")
    reports = [r for r in payload.get("reports") or [] if r.get("provider") == "mistral"]
    credentials = [a for a in payload.get("accountsWithoutUsage") or []
                   if a.get("provider") == "mistral" and a.get("type") == "api_key"]
    if not reports and not credentials:
        raise FileNotFoundError("no Mistral account in omp")
    # ponytail: add quota parsing when omp reports Mistral usage with a known schema.
    return {"account": "API key (omp)",
            "note": "Usage unavailable — omp does not report quota for this Mistral API key."}


def fetch_tokenharbor():
    """The Pass and free-model allowance of the account owning the Token Harbor key."""
    with open(os.path.join(HOME, ".tokenharbor", "config.json")) as f:
        key = json.load(f)["key"]
    d = http_json("https://tokenharbor.ai/api/cli/free-tier",
                  {"Authorization": "Bearer " + key, "User-Agent": "usage-meter/1.0"})
    # Both allowances share one 7-day window; reset_at is null until the first request.
    resets = iso_to_epoch(d.get("reset_at"))
    quotas = []
    if d.get("on_plan"):
        quotas.append(dict(window(d.get("plan_used_pct"), resets), label="Pass, weekly"))
    quotas.append(dict(window(d.get("used_pct"), resets), label="Free models, weekly"))
    out = {"plan": d.get("plan_name") or "Free", "quotas": quotas}
    if not d.get("models_enabled", True):
        out["note"] = "Free models are switched off in the dashboard (Data & privacy)."
    return out


def fetch_agy():
    """Read AGY's usage command only; percentages reported by AGY are remaining."""
    binary = os.path.join(HOME, ".local", "bin", "agy")
    if not os.access(binary, os.X_OK):
        binary = shutil.which("agy")
    if not binary:
        raise RuntimeError("AGY CLI not found (~/.local/bin/agy or PATH)")
    try:
        result = subprocess.run([binary, "-p", "/usage"], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=TIMEOUT, check=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError("AGY /usage failed: " + (e.stderr.strip() or "exit %d" % e.returncode)) from e
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("AGY /usage timed out after %ds" % TIMEOUT) from e
    out = {"groups": []}
    groups = {}
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 4 or any(not f.strip() or f != f.strip() for f in fields):
            raise ValueError("AGY /usage: expected group, label, remaining percentage and ISO reset (TSV)")
        name, label, remaining, reset = fields
        if not re.fullmatch(r"(?:\d+(?:\.\d+)?|\.\d+)%", remaining):
            raise ValueError("AGY /usage: invalid remaining percentage")
        pct = float(remaining[:-1])
        if not 0 <= pct <= 100:
            raise ValueError("AGY /usage: remaining percentage outside 0–100")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", reset):
            raise ValueError("AGY /usage: invalid ISO reset")
        used_label = re.sub(r"\s+remaining$", "", label, flags=re.IGNORECASE) + " (used)"
        quota = dict(window(100 - pct, iso_to_epoch(reset)), label=used_label)
        if name not in groups:
            groups[name] = {"name": name, "quotas": []}
            out["groups"].append(groups[name])
        groups[name]["quotas"].append(quota)
        key = ("five_hour" if "five hour" in label.lower() else
               "weekly" if "weekly" in label.lower() else None)
        if key and (key not in out or quota["pct"] > out[key]["pct"]):
            out[key] = quota
    if not groups:
        raise ValueError("AGY /usage: empty response")
    return out


def describe(e):
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (401, 403):
            return "login expired - open the CLI once to refresh it"
        return "HTTP %d" % e.code
    if isinstance(e, FileNotFoundError):
        return "not logged in (no saved login found)"
    if isinstance(e, urllib.error.URLError):
        return "network error"
    return type(e).__name__ + ": " + str(e)


def main():
    try:
        with open(CACHE_FILE) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}

    fetchers = {"claude": fetch_claude, "codex": fetch_codex, "commandcode": fetch_commandcode,
                "agy": fetch_agy, "mistral": fetch_mistral, "tokenharbor": fetch_tokenharbor}
    # `usage_fetch.py claude codex` fetches just those sources (the applet skips hidden ones).
    wanted = [a for a in sys.argv[1:] if a in fetchers] or list(fetchers)
    out = {"updated": int(time.time())}
    for name, fn in ((n, fetchers[n]) for n in wanted):
        try:
            out[name] = fn()
            out[name]["fetched"] = out["updated"]
            cache[name] = out[name]
        except Exception as e:  # keep the panel alive whatever goes wrong
            prev = cache.get(name)
            out[name] = dict(prev, stale=True) if prev else {}
            out[name]["error"] = describe(e)

    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(CACHE_FILE, "w") as f:
        json.dump(cache, f)
    print(json.dumps(out))


if __name__ == "__main__":
    main()
