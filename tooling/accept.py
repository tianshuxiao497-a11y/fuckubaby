import copy
import hashlib
import html
import json
import os
import platform
import plistlib
import shutil
import stat
import subprocess
import tempfile
import zipfile
from pathlib import Path

VERSION = "0.4.2.2"
ARCH = {"x86_64": "x64", "arm64": "arm64"}[platform.machine()]
APP = "Adaptive Trading Bot Live Customer.app"
BUILD = Path(tempfile.mkdtemp(dir=os.environ["RUNNER_TEMP"]))
OUT = Path(os.environ["OUT_DIR"])
OUT.mkdir(parents=True, exist_ok=True)

def run(*args):
    subprocess.run(args, check=True, timeout=300)

def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()

def product(directory):
    bundles = list(directory.glob("*.app"))
    assert len(bundles) == 1, bundles
    return bundles[0]

def load_plist(app):
    return plistlib.loads((app / "Contents/Info.plist").read_bytes())

def verify_layout(app):
    meta = load_plist(app)
    assert meta["CFBundleIdentifier"] == "com.adaptivetradingbot.live.customer"
    assert meta["CFBundleVersion"] == meta["CFBundleShortVersionString"] == VERSION
    exe = app / "Contents/MacOS" / meta["CFBundleExecutable"]
    binary_arches = subprocess.check_output(["lipo", "-archs", exe], text=True).strip().split()
    assert binary_arches == [platform.machine()], binary_arches
    assert os.access(exe, os.X_OK)
    resources = app / "Contents/Resources"
    assert checksum(resources / "app.asar") == os.environ["ASAR_SHA256"]
    runtime = resources / "app-runtime"
    assert checksum(runtime / "RUNTIME-MANIFEST.json") == os.environ["MANIFEST_SHA256"]
    manifest = json.loads((runtime / "RUNTIME-MANIFEST.json").read_text())
    assert manifest["mode"] == "BINANCE_SPOT_AND_FUTURES_MAINNET"
    assert manifest["version"] == VERSION + "-customer"
    records = {r["path"]: r["sha256"] for r in manifest["files"]}
    assert len(records) == 52
    for name, digest in records.items():
        assert not Path(name).is_absolute() and ".." not in Path(name).parts
        assert checksum(runtime / name) == digest

candidate = Path(os.environ["INTEL_CANDIDATE"])
assert checksum(candidate) == os.environ["CANDIDATE_SHA256"]
donor_dir = BUILD / "intel"
run("ditto","-x","-k",candidate,donor_dir)
donor = product(donor_dir)
if ARCH == "x64":
    app = donor
else:
    ref = BUILD / "arm64-base.zip"
    run("curl","--proto","=https","--proto-redir","=https","--fail","--silent","--show-error","--location","--retry","2","--max-time","240","-o",ref,os.environ["ARM_SOURCE"])
    assert checksum(ref) == "cc653d3da44f7ffd911be9e45f53cf74960caeb9de60ee22249b5edd702d4db6"
    dest = BUILD / "arm64"
    run("ditto","-x","-k",ref,dest)
    app = product(dest)
    if app.name != APP:
        app = app.rename(dest/APP)
    resources = app / "Contents/Resources"
    donor_resources = donor / "Contents/Resources"
    old_runtime = resources / "app-runtime"
    assert old_runtime.parent == resources and old_runtime.is_dir() and not old_runtime.is_symlink()
    shutil.rmtree(old_runtime)
    shutil.copytree(donor_resources / "app-runtime", old_runtime, symlinks=True)
    shutil.copyfile(donor_resources / "app.asar", resources / "app.asar")
    meta = load_plist(app)
    assert meta["CFBundleIdentifier"] == "com.adaptivetradingbot.live.customer"
    meta.update(CFBundleVersion=VERSION, CFBundleShortVersionString=VERSION, ElectronAsarIntegrity=load_plist(donor)["ElectronAsarIntegrity"])
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps(meta))
verify_layout(app)
# Older customer packages include unsigned helpers or a framework whose prior
# resource seal is incomplete. Sign native components from the inside out.
mach_headers = {bytes.fromhex(value) for value in ("feedface","cefaedfe","feedfacf","cffaedfe","cafebabe","bebafeca","cafebabf","bfbafeca")}
nested = []
for item in app.rglob("*"):
    if item.is_symlink(): continue
    if item.is_dir():
        if item.suffix in {".framework",".app",".xpc",".appex"}: nested.append(item)
    elif item.is_file() and (item.suffix == ".dylib" or (item.stat().st_mode & 0o111)):
        with item.open("rb") as binary:
            if binary.read(4) in mach_headers: nested.append(item)
for component in [*sorted(nested,key=lambda path:len(path.parts),reverse=True),app]:
    if component != app and subprocess.run(["codesign","--verify","--strict",component],capture_output=True).returncode == 0:
        continue
    args = ["codesign","--force","--sign","-","--timestamp=none"]
    if subprocess.run(["codesign","-d",component],capture_output=True).returncode == 0:
        args.append("--preserve-metadata=entitlements,flags")
    run(*args,component)
run("codesign","--verify","--deep","--strict",app)
qa_dir=BUILD/"native-qa"
qa_dir.mkdir()
run("open","-n","-W","-a",app,"--args","--self-test="+str(qa_dir))
if not (qa_dir/"RESULT.json").is_file():
    problem=qa_dir/"FAILED.txt"
    raise RuntimeError(problem.read_text(errors="replace")[:1400] if problem.is_file() else "Mac launch produced no test report")
qa=json.loads((qa_dir/"RESULT.json").read_text())
assert (qa["version"],qa["platform"],qa["arch"],qa["electron"])==(VERSION+"-customer","darwin",ARCH,"45.2.3")
assert all(qa[k] is True for k in ("passed","uiFontLoaded","twoWorkspaces","syntheticInterfaceOnly","unconfiguredStartBlocked","customerSubscriptionIntegrated","unlicensedStartBlocked"))
assert qa["realAccountReads"]==qa["exchangeOrders"]==0
assert all(qa["buttonFeedback"][k] is True for k in ("pending","confirmed","staleIgnored","invalidSave","invalidPreflight","stopPending","stopConfirmed"))
assert all(qa["settingsRoundTrip"][k] is True for k in ("restored","localTarget","exchangeValue","summaryVisible","detailsCollapsed","contractLimits","manualPosition","orderCounts","makerDefault","makerRestored"))
assert all(qa["tradeReporting"][k] is True for k in ("perOrder","roundTrip","fees","funding","longLeg","shortLeg","estimatedExitSeparate","unknownNotZero"))
assert all(qa["renderer"][m][k] is True for m in ("spot","futures") for k in ("externalImport","nodeDisabled","startDisabled"))
archive = OUT / f"AdaptiveTradingBot-Live-Buyer-Mac-{ARCH}-{VERSION}.zip"
run("ditto","-c","-k","--keepParent",app,archive)
runtime = app / "Contents/Resources/app-runtime/products"
with zipfile.ZipFile(archive, "a", zipfile.ZIP_DEFLATED) as z:
    for lang in ("ZH","EN"):
        text=(runtime/"live-customer-license"/f"README-{lang}.md").read_text()
        z.writestr(f"Guides/START-HERE-{lang}.md",text)
        z.writestr(f"Guides/START-HERE-{lang}.html",'<meta charset="utf-8"><pre style="white-space:pre-wrap">'+html.escape(text)+'</pre>')
    for name, folder in (("example-auto-margin.json","futures-live-pilot/live"),("example-futures-strategy.json","futures-live-pilot/live"),("example-live-strategy.json","spot-live-pilot/live")):
        z.write(runtime / folder / name,"Guides/"+name)
    for name in ("AdaptiveNotoSansSC.woff2","OFL.txt","DERIVATION.json"):
        z.write(runtime/"futures-live-pilot/live/fonts"/name,"Guides/fonts/"+name)
    z.writestr("NATIVE-ACCEPTANCE.json",json.dumps(qa,indent=2))
    receipt=[]
    for info in z.infolist():
        if not info.is_dir():
            with z.open(info) as s: receipt.append(hashlib.file_digest(s,"sha256").hexdigest()+"  "+info.filename)
    z.writestr("SHA256SUMS.txt","\n".join(receipt)+"\n")
roundtrip=BUILD/"final"
run("ditto","-x","-k",archive,roundtrip)
assert (roundtrip/"Guides/START-HERE-ZH.md").is_file() and (roundtrip/"Guides/START-HERE-EN.md").is_file()
final_app=product(roundtrip)
verify_layout(final_app)
run("codesign","--verify","--deep","--strict",final_app)
recheck_dir=BUILD/"unpacked-buyer-qa"
recheck_dir.mkdir()
run("open","-n","-W","-a",final_app,"--args","--self-test="+str(recheck_dir))
roundtrip_qa=json.loads((recheck_dir/"RESULT.json").read_text())
assert roundtrip_qa==qa, "Original and extracted buyer app test reports differ"
record={"platform":"Mac","arch":ARCH,"version":qa["version"],"file":archive.name,"sha256":checksum(archive),"bytes":archive.stat().st_size,"nativeSelfTestPassed":True,"futuresSettingsRoundTripVerified":True,"tradeReportingVerified":True,"customerSubscriptionIntegrated":True,"realOrdersSubmitted":0,"actualCredentialsUsed":False,"macZipPermissionsPreserved":True,"adHocSigned":True,"developerIdSigned":False,"notarized":False,"buyerZipOpenedAndRetested":True,"electron":qa["electron"],"gitHubRun":os.environ["GITHUB_RUN_ID"]}
(OUT/f"RESULT-Mac-{ARCH}.json").write_text(json.dumps(record,indent=2))
print(json.dumps(record))

