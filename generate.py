#!/usr/bin/env python3
"""
Generate a self-contained interactive git-activity dashboard for a GitHub org.

    python3 generate.py <org-or-url> [options]

Examples:
    python3 generate.py <org>
    python3 generate.py https://github.com/<org>
    python3 generate.py <org> --out ~/Desktop --no-archived
    python3 generate.py <org> --clones-dir /tmp/<org>-repos   # reuse existing bare clones

Pipeline (no LLM, fully deterministic):
    gh repo list  ->  git clone --bare  ->  git log --numstat
    ->  heuristic identity merge (+ optional curated --mapping override)
    ->  aggregate (daily per dev / per repo)  ->  inline ECharts + data into the
        index.html template  ->  dist/<org>-git-activity.html

Requirements: git, gh (authenticated, with read:org for private repos), python3.
The template `index.html` and `vendor/echarts.min.js` must sit next to this script.
"""
import argparse, json, os, re, subprocess, sys, unicodedata, glob, shutil, tempfile
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "index.html")
ECHARTS = os.path.join(HERE, "vendor", "echarts.min.js")

US = "\x1f"
FMT = "C" + US + "%H" + US + "%an" + US + "%ae" + US + "%aI"
BOT_RE = re.compile(r"\[bot\]|dependabot|github-action|renovate|snyk-bot|"
                    r"semantic-release|hashicorp-copywrite|copilot\b|mergify|greenkeeper", re.I)
NOREPLY_RE = re.compile(r"^(?:\d+\+)?([^@]+)@users\.noreply\.github\.com$", re.I)


# ---------------------------------------------------------------- helpers
def sh(args, **kw):
    return subprocess.run(args, capture_output=True, text=True, **kw)

def parse_org(s):
    s = s.strip().rstrip("/")
    m = re.search(r"github\.com[/:]+([^/]+)", s)
    return (m.group(1) if m else s)

def list_repos(org, include_forks, include_archived):
    p = sh(["gh", "repo", "list", org, "--limit", "1000", "--json",
            "name,isFork,isArchived"])
    if p.returncode != 0:
        sys.exit(f"gh repo list failed: {p.stderr.strip()}")
    repos = json.loads(p.stdout)
    out = []
    for r in repos:
        if r["isFork"] and not include_forks:
            continue
        if r["isArchived"] and not include_archived:
            continue
        out.append(r["name"])
    return sorted(out)


# ---------------------------------------------------------------- clone + extract
def clone_one(org, name, repos_dir):
    dest = os.path.join(repos_dir, name + ".git")
    if os.path.isdir(dest):
        return ("skip", name)
    p = sh(["git", "clone", "--bare", "--quiet",
            f"git@github.com:{org}/{name}.git", dest])
    if p.returncode != 0:  # retry over https (no ssh key / public repo)
        p = sh(["git", "clone", "--bare", "--quiet",
                f"https://github.com/{org}/{name}.git", dest])
    return ("ok" if p.returncode == 0 else "fail", name)

def clone_all(org, names, repos_dir, jobs):
    os.makedirs(repos_dir, exist_ok=True)
    ok = fail = 0
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        for status, name in ex.map(lambda n: clone_one(org, n, repos_dir), names):
            if status == "fail":
                fail += 1; sys.stderr.write(f"  clone FAIL {name}\n")
            elif status == "ok":
                ok += 1
    sys.stderr.write(f"cloned: {ok} ok, {fail} fail (+reused existing)\n")

def extract(repos_dir):
    """Yield per-commit dicts from every bare repo on its default branch (HEAD)."""
    for gd in sorted(glob.glob(os.path.join(repos_dir, "*.git"))):
        repo = os.path.basename(gd)[:-4]
        p = sh(["git", "-C", gd, "log", "HEAD", "--no-merges", "--numstat",
                "--date=iso-strict", "--pretty=format:" + FMT])
        if p.returncode != 0:
            continue  # empty repo / no HEAD
        cur = None
        for line in p.stdout.split("\n"):
            if line.startswith("C" + US):
                if cur: yield cur
                _, h, name, email, date = line.split(US)
                cur = {"repo": repo, "name": name, "email": email,
                       "date": date, "add": 0, "del": 0}
            elif line.strip() and cur is not None:
                parts = line.split("\t")
                if len(parts) >= 3:
                    a, d = parts[0], parts[1]
                    if a != "-": cur["add"] += int(a)
                    if d != "-": cur["del"] += int(d)
        if cur: yield cur


# ---------------------------------------------------------------- identity merge
def fold(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s.strip().lower())

class UF:
    def __init__(self): self.p = {}
    def find(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]; x = self.p[x]
        return x
    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb: self.p[ra] = rb

def heuristic_identity(commits, override):
    """Cluster emails by real human, return {email_lower: {canonical, is_bot}}.
    Signals: shared full display name, GitHub-noreply username == another email's
    local-part, shared noreply username. Conservative (no bare local-part merges)."""
    from collections import defaultdict, Counter
    names = defaultdict(Counter)      # email -> display-name counter
    for c in commits:
        names[c["email"].strip().lower()][c["name"].strip()] += 1
    emails = list(names)

    local_of = {}; ghuser_of = {}; realname_of = {}
    by_realname = defaultdict(list); by_ghuser = defaultdict(list); by_local = defaultdict(list)
    for em in emails:
        local = re.sub(r"\+.*$", "", em.split("@")[0]).replace(".", "")
        local_of[em] = local
        by_local[local].append(em)
        m = NOREPLY_RE.match(em)
        if m:
            ghuser_of[em] = fold(m.group(1)).replace(" ", "")
            by_ghuser[ghuser_of[em]].append(em)
        # a "real" display name = has a space and is mostly letters
        disp = names[em].most_common(1)[0][0] if names[em] else ""
        fn = fold(disp)
        if " " in fn and re.fullmatch(r"[a-z .,'\-]+", fn):
            realname_of[em] = fn
            by_realname[fn].append(em)

    uf = UF()
    for em in emails: uf.find(em)
    for grp in by_realname.values():          # same full name
        for e in grp[1:]: uf.union(grp[0], e)
    for grp in by_ghuser.values():            # same noreply username
        for e in grp[1:]: uf.union(grp[0], e)
    for em, gh in ghuser_of.items():          # noreply username == someone's local-part
        for other in by_local.get(gh, []):
            uf.union(em, other)

    clusters = defaultdict(list)
    for em in emails: clusters[uf.find(em)].append(em)

    mapping = {}
    for members in clusters.values():
        # canonical display: prefer a spaced full name, by total commits
        cand = Counter()
        for em in members:
            for nm, cnt in names[em].items():
                cand[nm] += cnt
        spaced = [(nm, c) for nm, c in cand.items() if " " in nm]
        canonical = (max(spaced, key=lambda x: x[1])[0] if spaced
                     else cand.most_common(1)[0][0])
        is_bot = any(BOT_RE.search(em) or BOT_RE.search(nm)
                     for em in members for nm in names[em])
        for em in members:
            mapping[em] = {"canonical": canonical, "is_bot": is_bot}

    if override:                              # curated map wins where provided
        for em, v in override.items():
            mapping[em.strip().lower()] = {"canonical": v["canonical"],
                                           "is_bot": bool(v.get("is_bot", False))}
    return mapping


# ---------------------------------------------------------------- aggregate
def aggregate(commits, mapping, org):
    from collections import defaultdict
    dev_tot = defaultdict(lambda: {"commits":0,"add":0,"del":0,"bot":False,"first":"9","last":"0"})
    repo_tot = defaultdict(lambda: {"commits":0,"add":0,"del":0})
    by_dev = defaultdict(lambda: [0,0,0])
    by_repo = defaultdict(lambda: [0,0,0])
    days_set = set()

    def resolve(em):
        v = mapping.get(em)
        return (v["canonical"], v["is_bot"]) if v else (em, bool(BOT_RE.search(em)))

    rows = list(commits)
    for c in rows:
        em = c["email"].strip().lower()
        canon, is_bot = resolve(em)
        day = c["date"][:10]; days_set.add(day)
        a, d = c["add"], c["del"]
        t = dev_tot[canon]
        t["commits"]+=1; t["add"]+=a; t["del"]+=d; t["bot"]=t["bot"] or is_bot
        if day<t["first"]: t["first"]=day
        if day>t["last"]:  t["last"]=day
        r = repo_tot[c["repo"]]; r["commits"]+=1; r["add"]+=a; r["del"]+=d
        k=(day,canon); by_dev[k][0]+=1; by_dev[k][1]+=a; by_dev[k][2]+=d

    # by_repo split by the dev's *final* bot status (conservation when bots excluded)
    for c in rows:
        canon, _ = resolve(c["email"].strip().lower())
        day = c["date"][:10]
        b = 1 if dev_tot[canon]["bot"] else 0
        k=(day,c["repo"],b); by_repo[k][0]+=1; by_repo[k][1]+=c["add"]; by_repo[k][2]+=c["del"]

    days = sorted(days_set); di = {d:i for i,d in enumerate(days)}
    devs = sorted(dev_tot.items(), key=lambda kv:-kv[1]["commits"])
    dev_names=[n for n,_ in devs]; dvi={n:i for i,n in enumerate(dev_names)}
    devs_out=[{"name":n,"isBot":v["bot"],"commits":v["commits"],"additions":v["add"],
               "deletions":v["del"],"first":v["first"],"last":v["last"]} for n,v in devs]
    repos = sorted(repo_tot.items(), key=lambda kv:-kv[1]["commits"])
    repo_names=[n for n,_ in repos]; rpi={n:i for i,n in enumerate(repo_names)}
    repos_out=[{"name":n,"commits":v["commits"],"additions":v["add"],"deletions":v["del"]} for n,v in repos]
    byDev=sorted([[di[d],dvi[n],v[0],v[1],v[2]] for (d,n),v in by_dev.items()])
    byRepo=sorted([[di[d],rpi[n],b,v[0],v[1],v[2]] for (d,n,b),v in by_repo.items()])

    return {
        "org": org,
        "days": days, "devs": devs_out, "repos": repos_out,
        "byDev": byDev, "byRepo": byRepo,
        "totals": {
            "commits": len(rows),
            "additions": sum(c["add"] for c in rows),
            "deletions": sum(c["del"] for c in rows),
            "repos": len(repos_out),
            "devs": len([d for d in devs_out if not d["isBot"]]),
            "bots": len([d for d in devs_out if d["isBot"]]),
            "firstDay": days[0] if days else "", "lastDay": days[-1] if days else "",
        },
    }


# ---------------------------------------------------------------- bundle
def bundle(payload, out_path):
    html = open(TEMPLATE, encoding="utf-8").read()
    echarts = open(ECHARTS, encoding="utf-8").read()
    data = "window.GIT_ACTIVITY = " + json.dumps(payload, ensure_ascii=False,
                                                 separators=(",", ":")) + ";\n"
    def repl(html, pat, content, label):
        new, n = re.subn(pat, lambda m: "<script>\n"+content+"\n</script>", html, flags=re.I)
        if n == 0: sys.exit(f"template missing {label} <script> tag")
        return new
    html = repl(html, r'<script[^>]*src=["\'][^"\']*echarts[^"\']*["\'][^>]*></script>',
                echarts, "ECharts")
    html = repl(html, r'<script[^>]*src=["\']\.?/?data\.js["\'][^>]*></script>',
                data, "data.js")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    open(out_path, "w", encoding="utf-8").write(html)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Generate a git-activity dashboard for a GitHub org.")
    ap.add_argument("org", help="org name or GitHub URL (e.g. <org> or https://github.com/<org>)")
    ap.add_argument("--out", default=os.path.join(HERE, "dist"), help="output directory (default: ./dist)")
    ap.add_argument("--workdir", default=None, help="where to clone repos (default: temp dir, removed after)")
    ap.add_argument("--clones-dir", default=None, help="reuse existing bare clones here, skip cloning")
    ap.add_argument("--mapping", default=None, help="curated identity override JSON {by_email:{email:{canonical,is_bot}}}")
    ap.add_argument("--no-archived", action="store_true", help="exclude archived repos")
    ap.add_argument("--include-forks", action="store_true", help="include forks")
    ap.add_argument("--jobs", type=int, default=12, help="parallel clone jobs (default 12)")
    ap.add_argument("--keep-clones", action="store_true", help="don't delete the temp clone dir")
    args = ap.parse_args()

    org = parse_org(args.org)
    sys.stderr.write(f"org: {org}\n")

    override = {}
    if args.mapping:
        override = json.load(open(args.mapping)).get("by_email", {})
        sys.stderr.write(f"curated mapping: {len(override)} emails\n")

    if args.clones_dir:
        repos_dir = args.clones_dir
        tmp = None
        sys.stderr.write(f"reusing clones in {repos_dir}\n")
    else:
        tmp = args.workdir or tempfile.mkdtemp(prefix=f"gitstats-{org}-")
        repos_dir = os.path.join(tmp, "repos")
        names = list_repos(org, args.include_forks, not args.no_archived)
        sys.stderr.write(f"{len(names)} repos to clone\n")
        clone_all(org, names, repos_dir, args.jobs)

    sys.stderr.write("extracting commits...\n")
    commits = list(extract(repos_dir))
    if not commits:
        sys.exit("no commits found (empty org, missing access, or bad clones dir)")
    sys.stderr.write(f"{len(commits)} commits\n")

    mapping = heuristic_identity(commits, override)
    payload = aggregate(commits, mapping, org)
    out_path = os.path.join(os.path.expanduser(args.out), f"{org}-git-activity.html")
    bundle(payload, out_path)

    t = payload["totals"]
    sys.stderr.write(f"\n  {t['commits']} commits · {t['repos']} repos · "
                     f"{t['devs']} devs (+{t['bots']} bots) · {t['firstDay']} -> {t['lastDay']}\n")
    print(out_path)

    if tmp and not args.keep_clones and not args.clones_dir:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
