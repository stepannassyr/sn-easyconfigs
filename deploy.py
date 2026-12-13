#!/usr/bin/env python3

import argparse
import fnmatch
import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import urllib.request
from pathlib import Path

# --- Constants & Configuration ---
AOR_VER = "26.01"
CURRENT_STAGE = "2026"
STAGES = ["2026"]
STAGE_EB_VERSION = {"2026": "5.3.0"}

BASE_ARCHS = {
    "SandyBridge": "x86_64", "Haswell": "x86_64", "Piledriver": "x86_64",
    "Zen": "x86_64", "Zen2": "x86_64",
    "Cortex-A72": "aarch64", "Kunpeng920": "aarch64", "ThunderX2": "aarch64",
    "SpacemiTX60" : "riscv64", "SpacemiTX100" : "riscv64",
}

# Optimisation flags per architecture, keyed by the compiler name EasyBuild uses
# in EASYBUILD_OPTARCH (GCCcore, GCC, Clang, ...). This is the single source of
# truth for architecture flags: they are rendered into the
# Developers/InstallSoftware module (see lua_optarch_table) and used for the
# Arm Optimized Routines build.
ARCH_CFLAGS = {
    "SandyBridge": {
        "GCC": "-march=sandybridge -mtune=sandybridge",
        "Intel": "xAVX",
    },
    "Haswell": {
        "GCCcore": "-march=haswell -mtune=haswell",
        "GCC": "-march=haswell -mtune=haswell",
        "Intel": "xCORE-AVX2",
        "Clang": "-march=haswell -mtune=haswell",
    },
    "Piledriver": {
        "GCCcore": "-march=bdver2 -mtune=bdver2",
        "GCC": "-march=bdver2 -mtune=bdver2",
        "Intel": "xCORE-AVX2",
        "Clang": "-march=bdver2 -mtune=bdver2",
    },
    "Zen": {
        "GCCcore": "-march=znver1 -mtune=znver1",
        "GCC": "-march=znver1 -mtune=znver1",
        "Intel": "xCORE-AVX2",
        "Clang": "-march=znver1 -mtune=znver1",
    },
    "Zen2": {
        "GCCcore": "-march=znver2 -mtune=znver2",
        "GCC": "-march=znver2 -mtune=znver2",
        "Intel": "xCORE-AVX2",
        "Clang": "-march=znver2 -mtune=znver2",
    },
    "Cortex-A72": {
        "GCCcore": "-march=armv8-a+fp+simd+crc -mtune=cortex-a72",
        "GCC": "-march=armv8-a+fp+simd+crc -mtune=cortex-a72",
        "armhpc": "-march=armv8-a+fp+simd+crc -mcpu=cortex-a72 -mtune=cortex-a72",
        "Clang": "-march=armv8-a+fp+simd+crc -mcpu=cortex-a72 -mtune=cortex-a72",
        "armlinux": "-march=armv8-a+fp+simd+crc -mcpu=cortex-a72 -mtune=cortex-a72",
    },
    "Kunpeng920": {
        "GCCcore": "-march=armv8.2-a+crypto+dotprod+fp16fml -mcpu=tsv110+dotprod+fp16fml",
        "GCC": "-march=armv8.2-a+crypto+dotprod+fp16fml -mcpu=tsv110+dotprod+fp16fml",
        "armhpc": "-march=armv8.2-a+crypto+dotprod+fp16fml -mcpu=tsv110+dotprod+fp16fml",
        "Clang": "-march=armv8.2-a+crypto+dotprod+fp16fml -mcpu=tsv110+dotprod+fp16fml",
        "armlinux": "-march=armv8.2-a+crypto+dotprod+fp16fml -mcpu=tsv110+dotprod+fp16fml",
    },
    "ThunderX2": {
        "GCCcore": "-march=armv8.1-a+fp+simd+crc -mtune=thunderx2t99",
        "GCC": "-march=armv8.1-a+fp+simd+crc -mtune=thunderx2t99",
        "armhpc": "-march=armv8.1-a+fp+simd+crc -mcpu=thunderx2t99 -mtune=thunderx2t99",
        "Clang": "-march=armv8.1-a+fp+simd+crc -mcpu=thunderx2t99 -mtune=thunderx2t99",
        "armlinux": "-march=armv8.1-a+fp+simd+crc -mcpu=thunderx2t99 -mtune=thunderx2t99",
    },
    # SpacemiT K1 (X60) and K3 (X100): common RV64GCV baseline so that a stack
    # built on one board also runs on the other
    "SpacemiTX60": {
        "GCCcore": "-march=rv64gcv -mtune=spacemit-x60",
        "GCC": "-march=rv64gcv -mtune=spacemit-x60",
        "Clang": "-march=rv64gcv -mtune=spacemit-x60",
    },
    "SpacemiTX100": {
        "GCCcore": "-march=rv64gcv -mtune=spacemit-x60",
        "GCC": "-march=rv64gcv -mtune=spacemit-x60",
        "Clang": "-march=rv64gcv -mtune=spacemit-x60",
    },
    # Intel Xeon Phi (Booster), not offered as a deployment platform
    "KNL": {
        "GCCcore": "-march=haswell -mtune=haswell",
        "GCC": "-march=knl -mtune=knl -ftree-vectorize",
        "Intel": "xMIC-AVX512",
    },
}

# Additional per-architecture settings rendered into the Developers module:
#   armoptprefix:  value for $ARMOPTPREFIX; also enables arm-optimized-routines
#   robot_overlay: subdirectory of the Golden_Repo prepended to EASYBUILD_ROBOT
ARCH_EXTRAS = {
    "Cortex-A72": {"armoptprefix": "Cortex-A72"},
    "Kunpeng920": {"armoptprefix": "Generic-AArch64"},
    "ThunderX2": {"armoptprefix": "ThunderX2CN99"},
    "KNL": {"robot_overlay": "knl_overlay"},
}

DEFINED_ARCHS = [arch for arch in ARCH_CFLAGS if arch in BASE_ARCHS]

CACHE_FILE = ".deploy_cache.json"

# --- Helper Functions ---
def run_cmd(cmd, shell=False, check=True, capture_output=False, env=None, cwd=None):
    """Helper to run subprocess commands (Python 3.6 compatible)."""
    kwargs = {
        'shell': shell,
        'check': check,
        'universal_newlines': True,  # Equivalent to text=True in Python < 3.7
        'env': env,
        'cwd': cwd                   # <--- Added cwd here
    }
    
    if capture_output:
        kwargs['stdout'] = subprocess.PIPE
        kwargs['stderr'] = subprocess.PIPE

    try:
        return subprocess.run(cmd, **kwargs)
    except subprocess.CalledProcessError as e:
        print(f"Error executing command: {cmd}")
        if capture_output:
            print(e.stderr)
        sys.exit(1)

def arch_gccflags(arch):
    """Return the GCC optimisation flags configured for an architecture.

    :param arch: architecture name, e.g. 'SpacemiTX60'
    :return: flags string, or an empty string if the architecture defines none
    """
    return ARCH_CFLAGS.get(arch, {}).get("GCC", "")

def lua_optarch_table():
    """Render ARCH_CFLAGS as a Lua table body mapping architecture to EASYBUILD_OPTARCH.

    :return: one table entry per architecture, newline separated
    """
    entries = []
    for arch, flags in ARCH_CFLAGS.items():
        optarch = ";".join("%s:%s" % (compiler, value) for compiler, value in flags.items())
        entries.append('    ["%s"] = "%s",' % (arch, optarch))
    return "\n".join(entries)

def lua_arch_extras_table():
    """Render ARCH_EXTRAS as a Lua table body of per-architecture extras.

    :return: one table entry per architecture, newline separated
    """
    entries = []
    for arch, extras in ARCH_EXTRAS.items():
        fields = ", ".join('%s = "%s"' % (key, value) for key, value in extras.items())
        entries.append('    ["%s"] = { %s },' % (arch, fields))
    return "\n".join(entries)

def host_archs(hostname, platforms):
    """Return the architectures that belong to the platform(s) this host matches.

    Each platform tree is populated with the software of its own architecture
    only, so a K1 node must not install anything into the K3 tree (and vice
    versa). Platforms are matched against $HOSTNAME with the same glob patterns
    used by the generated switch_stage.sh.

    :param hostname: hostname of the current node
    :param platforms: list of platform dicts with 'name', 'arch' and 'pattern'
    :return: list of architecture names, in platform order, without duplicates
    """
    archs = []
    for platform in platforms:
        if fnmatch.fnmatch(hostname, platform["pattern"]) and platform["arch"] not in archs:
            archs.append(platform["arch"])
    return archs

def unversioned_python_pkgs(candidates=("tqdm", "ubuntu-drivers-common", "xkit")):
    """Return the system Python packages whose metadata reports version 0.0.0.

    Some distro packages (python3-tqdm, xkit and ubuntu-drivers-common on
    Bianbu) ship metadata without a version. EasyBuild's Python sanity check
    reads the whole `pip list` of the system Python, mistakes those for broken
    installations and fails the build of EasyBuild itself. They belong to the
    OS rather than to the deployment, so the ones actually present (and really
    reporting 0.0.0) are passed to --ignore-pip-unversioned-pkgs.

    :param candidates: package names to inspect
    :return: list of package names that report version 0.0.0
    """
    unversioned = []
    for pkg in candidates:
        try:
            if importlib.metadata.version(pkg) == "0.0.0":
                unversioned.append(pkg)
        except importlib.metadata.PackageNotFoundError:
            continue
    return unversioned

def load_cache():
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, 'r') as f:
            return json.load(f)
    return {}

def save_cache(cache_data):
    with open(CACHE_FILE, 'w') as f:
        json.dump(cache_data, f, indent=4)

def get_input(prompt_text, arg_value, cache, cache_key, default=""):
    """Prioritizes 1. CLI Arg, 2. Cache, 3. User Input."""
    if arg_value is not None:
        cache[cache_key] = arg_value
        return arg_value

    cached_val = cache.get(cache_key)
    if cached_val:
        user_in = input(f"{prompt_text} [{cached_val}] (cached): ").strip()
        val = user_in if user_in else cached_val
    else:
        full_prompt = f"{prompt_text} [{default}]: " if default else f"{prompt_text}: "
        val = input(full_prompt).strip() or default

    cache[cache_key] = val
    return val

# --- Main Script ---
def main():
    if os.geteuid() == 0:
        print("Please don't run this script as root")
        sys.exit(1)

    print("This script will deploy an EasyBuild-based software stack on this machine\n")

    # --- CLI Arguments ---
    parser = argparse.ArgumentParser(description="Deploy EasyBuild-based software stack.")
    parser.add_argument('--sitecontact', help="Email of the site contact")
    parser.add_argument('--swgroup', help="Group managing the software")
    parser.add_argument('--installpath', help="Installation path")
    parser.add_argument('--scriptpath', help="Environment script path")
    parser.add_argument('--armpath', help="Aarch64 tools script path")
    parser.add_argument('--skip-depcheck', action='store_true', help="Skip dependency check and optional software install")
    parser.add_argument('--install-aor', choices=['y', 'n'], help="Install Arm Optimized Routines (y/n)")
    args = parser.parse_args()

    cache = load_cache()
    repodir = os.path.dirname(os.path.abspath(__file__))

    # --- OS Detection ---
    print("Checking if your OS has lsb_release: ", end="", flush=True)
    if shutil.which("lsb_release"):
        print("found")
        os_name = run_cmd(["lsb_release", "-i"], capture_output=True).stdout.split(":")[-1].strip()
        os_ver = run_cmd(["lsb_release", "-r"], capture_output=True).stdout.split(":")[-1].strip()
        if os_ver == "rolling":
            os_ver = "(rolling release)"
        os_arch = os.uname().machine
        print(f"You are running {os_name} {os_ver} on the {os_arch} architecture")
    else:
        print("not found\nProceeding without OS detection")
        os_arch = os.uname().machine

    print()

    # --- Gather Inputs ---
    sitecontact = get_input("Please enter the email of the site contact", args.sitecontact, cache, "sitecontact")
    if not sitecontact:
        print("Can't proceed without a site contact!")
        sys.exit(1)

    swgroup = get_input("Please enter the name of the group that will manage software", args.swgroup, cache, "swgroup", "software")

    print(f"Checking if {os.environ.get('USER')} is part of group {swgroup}... ", end="")
    groups = run_cmd(["id", "-nG"], capture_output=True).stdout.split()
    if swgroup in groups:
        print("yes")
    else:
        print("no. Please add the user to the group and try again.")
        sys.exit(1)

    installpath = get_input("Where would you like to install software?", args.installpath, cache, "installpath", "/software")
    print(f"Checking if {installpath} is writable... ", end="")
    if os.access(installpath, os.W_OK):
        print("yes")
    else:
        print("no. aborting...")
        sys.exit(1)

    env_scriptname = "zz_eb_sw_stack.sh"
    default_scriptpath = f"/etc/profile.d/{env_scriptname}"
    scriptpath = get_input("Where would you like to install the environment script?", args.scriptpath, cache, "scriptpath", default_scriptpath)

    script_use_sudo = False
    scriptdir = os.path.dirname(scriptpath)
    print(f"Checking if {scriptdir} is writable... ", end="")
    if os.access(scriptdir, os.W_OK):
        print("yes")
    else:
        ans = get_input(f"no. use sudo to write to {scriptdir}? (Y/n)", None, cache, "use_sudo", "Y")
        if ans.lower().startswith('y'):
            script_use_sudo = True
            print("will use sudo to write the environment script")
        else:
            print("aborting")
            sys.exit(1)

    # Repository checks
    required_dirs = ['Golden_Repo', 'templates', 'dev_modules', 'Custom_Toolchains', 'Custom_EasyBlocks', 'Custom_MNS']
    if all(os.path.isdir(os.path.join(repodir, d)) for d in required_dirs):
        print(f"Will use {repodir} as the directory of the easyconfig repository")
    else:
        print(f"{repodir} is not the easyconfig repository. Did you move this script? Why would you do that?!")

    print("\n\nThe software stack can be deployed for multiple platforms (at least one)...")

    # --- Platform Collection ---
    platforms = cache.get("platforms", [])
    if platforms:
        print("Loaded platforms from cache:")
        for p in platforms:
            print(f"  - {p['name']} ({p['arch']}): pattern '{p['pattern']}'")
        add_more = input("Add more platforms or overwrite? (y/N/overwrite): ").strip().lower()
        if add_more == 'overwrite':
            platforms = []

    aarch64_exists = any(BASE_ARCHS.get(p['arch']) == "aarch64" for p in platforms)

    while True:
        nextplatform = input("Enter the next platform (empty to stop): ").strip()
        if not nextplatform:
            break
        print("Following Architectures are already defined: " + ", ".join(DEFINED_ARCHS))
        nextarch = input(f"Enter the architecture name for {nextplatform}: ").strip()
        if not nextarch:
            print("Can't add platform without an architecture!")
            continue
        if nextarch not in ARCH_CFLAGS:
            print(f"Unknown architecture {nextarch}! Known architectures: " + ", ".join(ARCH_CFLAGS))
            continue
        nextpattern = input(f"Enter the pattern to match $HOSTNAME against for {nextplatform}: ").strip()
        if not nextpattern:
            print("Can't add platform without a pattern!")
            continue

        platforms.append({"name": nextplatform, "arch": nextarch, "pattern": nextpattern})
        if BASE_ARCHS.get(nextarch) == "aarch64":
            aarch64_exists = True

    if not platforms:
        print("Can't proceed without at least one platform")
        sys.exit(1)

    cache["platforms"] = platforms
    save_cache(cache) # Save progress

    archs_to_symlink = list(set([p["arch"] for p in platforms]))

    # The platform tree is selected by $HOSTNAME in switch_stage.sh, so only
    # build for the architecture(s) of the platform this node belongs to;
    # building another platform's architecture here would populate the wrong
    # tree (and overwrite its modules, since module paths carry no arch).
    hostname = os.uname().nodename
    archs_here = host_archs(hostname, platforms)

    arm_tools_env_scriptpath = ""
    if aarch64_exists:
        arm_tools_env_scriptpath = get_input("Where to install the script loading aarch64-tools?", args.armpath, cache, "arm_tools_scriptpath", f"{installpath}/arm-tools.sh")
        Path(arm_tools_env_scriptpath).touch(exist_ok=True)
        save_cache(cache)

    # --- File Generation ---
    with tempfile.TemporaryDirectory() as tmpdir:
        print(f"Created temporary directory {tmpdir}")

        # env script
        env_sh_content = f"""#!/bin/bash
# LMOD SitePackage.lua location and style
export LMOD_PACKAGE_PATH={installpath}
export LMOD_AVAIL_STYLE="system:<en_grouped>"

# System modules (Architecture, etc...)
export MODULEPATH=$MODULEPATH:{installpath}/system/modulefiles

# Load sw stack
if [ -z ${{EBSWSTAGE+x}} ]; then
    . {installpath}/switch_stage.sh -q
else
    . {installpath}/switch_stage.sh -q -s $EBSWSTAGE
fi
"""
        tmp_env = os.path.join(tmpdir, env_scriptname)
        with open(tmp_env, 'w') as f:
            f.write(env_sh_content)

        print(f"Moving environment script to {scriptpath}")
        if script_use_sudo:
            run_cmd(["sudo", "cp", tmp_env, scriptpath])
            run_cmd(["sudo", "chmod", "775", scriptpath])
        else:
            shutil.copy(tmp_env, scriptpath)
            os.chmod(scriptpath, 0o775)

        # SitePackage.lua
        print("Generating SitePackage.lua")
        sp_template = os.path.join(repodir, "templates", "SitePackage.lua.in")
        with open(sp_template, 'r') as f:
            sp_data = f.read()

        sp_data = sp_data.replace("%SOFTWAREPREFIX%", installpath)
        sp_data = sp_data.replace("%SITECONTACT%", sitecontact)
        platform_names = ",".join([p["name"] for p in platforms])
        sp_data = sp_data.replace("%PLATFORMS%", f'"{platform_names}"')

        with open(os.path.join(installpath, "SitePackage.lua"), 'w') as f:
            f.write(sp_data)

        # InstallSoftware.lua
        develdir = os.path.join(installpath, "modules", "devel", "Developers")
        os.makedirs(develdir, exist_ok=True)
        print("Generating InstallSoftware.lua")

        is_template = os.path.join(repodir, "dev_modules", "Developers", "InstallSoftware.lua.in")
        with open(is_template, 'r') as f:
            is_data = f.read()
        is_data = is_data.replace("%SWGROUP%", swgroup)
        is_data = is_data.replace("%SITECONTACT%", sitecontact)
        is_data = is_data.replace("%OPTARCH%", lua_optarch_table())
        is_data = is_data.replace("%ARCH_EXTRAS%", lua_arch_extras_table())

        with open(os.path.join(develdir, "InstallSoftware.lua"), 'w') as f:
            f.write(is_data)

        # Copy Stages
        print(f"Copying Stages to {installpath}/modules/devel/")
        src_stages = os.path.join(repodir, "dev_modules", "Stages")
        dest_stages = os.path.join(installpath, "modules", "devel", "Stages")
        if os.path.exists(dest_stages):
            shutil.rmtree(dest_stages)
        shutil.copytree(src_stages, dest_stages)

        # switch_stage.sh
        platform_cases_str = ""
        for p in platforms:
            base_a = BASE_ARCHS.get(p["arch"], "unknown")
            platform_cases_str += f"""
    {p['pattern']})
        platform="{p['name']}"
        LOADARCH="{p['arch']}"
        BASEARCH="{base_a}"
        ;;"""

        arm_tools_call = f". {arm_tools_env_scriptpath}" if aarch64_exists else ""

        switch_sh_content = f"""#!/bin/bash
quiet=0
stage="2026"

OPTIND=1
while getopts "qs:" opt; do
    case ${{opt}} in
    q ) quiet=1 ;;
    s ) stage=$OPTARG; quiet=1 ;;
    \? ) echo "Usage: $0 [-s]"; exit 0 ;;
    esac
done
shift $((OPTIND-1))

if [[ 0 == $quiet ]]; then echo "Unloading all modules"; fi

if [[ -n ${{EBSWSTAGE}} ]]; then
    if [[ 0 == $quiet ]]; then echo "$EBSWSTAGE is set. Will use this stage"; fi
    stage=${{EBSWSTAGE}}
fi

case "$HOSTNAME" in {platform_cases_str}
    *) platform="unknown" ;;
esac
export ARCHITECTURE=$LOADARCH

module --force purge
export SOFTWAREPREFIX={installpath}
export SOFTWAREPLATFORM=$platform
export SOFTWAREROOT={installpath}/$platform
export MODULEPATH={installpath}/$platform/Stages/$stage/UI/Compilers:{installpath}/$platform/Stages/$stage/UI/Tools:{installpath}/modules/system:{installpath}/modules/custom

if [[ $BASEARCH == "aarch64" ]]; then
    {arm_tools_call or ":"}
fi

if [[ -z ${{EASYCONFIGREPO}} ]]; then
    export EASYCONFIGREPO="{repodir}"
fi

if [[ 0 == $quiet ]]; then
    module load Architecture/$LOADARCH
    echo "Switched to EasyBuild-based software-stack"
else
    module load Architecture/.$LOADARCH
fi
"""
        with open(os.path.join(installpath, "switch_stage.sh"), 'w') as f:
            f.write(switch_sh_content)
        os.chmod(os.path.join(installpath, "switch_stage.sh"), 0o775)

        # Architecture modules
        archdir = os.path.join(installpath, "modules", "system", "Architecture")
        os.makedirs(archdir, exist_ok=True)

        somearch_template = os.path.join(repodir, "templates", "Architecture", "somearch.lua.in")
        with open(somearch_template, 'r') as f:
            sa_data = f.read()
        sa_data = sa_data.replace("%PLATFORMS%", ",".join([f'"{p["name"]}"' for p in platforms]))

        archmaster = os.path.join(archdir, "somearch.lua")
        with open(archmaster, 'w') as f:
            f.write(sa_data)

        print("Creating module symlinks for all Architectures.")
        for arch in archs_to_symlink:
            sym_target1 = os.path.join(archdir, f"{arch}.lua")
            sym_target2 = os.path.join(archdir, f".{arch}.lua")
            if os.path.lexists(sym_target1): os.remove(sym_target1)
            if os.path.lexists(sym_target2): os.remove(sym_target2)
            os.symlink(archmaster, sym_target1)
            os.symlink(archmaster, sym_target2)

        # --- Dependency Check & Optional Installs ---
        if args.skip_depcheck:
            print("Skipping dependency check and optional installs as requested.")
        else:
            dep_ans = get_input("Does the current node belong to one of the platforms? (perform dependency check)", None, cache, "depcheck", "Y")
            if not dep_ans.lower().startswith('y'):
                print("Finished")
                sys.exit(0)

            if os_arch == "aarch64":
                aor_ans = get_input("You are on aarch64. Would you like to install Arm Optimized Routines? (Y/n)", args.install_aor, cache, "install_aor", "Y")
                if aor_ans.lower().startswith('y'):
                    print("Installing arm optimized routines for all architectures")
                    for arch in archs_to_symlink:
                        if os.uname().machine != BASE_ARCHS.get(arch):
                            print(f"Skipping Architecture {arch} (node basearch mismatch)")
                            continue

                        aor_path = os.path.join(installpath, "libs", "arm-optimized-routines", AOR_VER, arch)
                        print(f"Installing version {AOR_VER} into {aor_path}")

                        aor_url = f"https://github.com/ARM-software/optimized-routines/archive/refs/tags/v{AOR_VER}.tar.gz"
                        tar_path = os.path.join(tmpdir, f"v{AOR_VER}.tar.gz")
                        urllib.request.urlretrieve(aor_url, tar_path)

                        with tarfile.open(tar_path, "r:gz") as tar:
                            tar.extractall(path=tmpdir)

                        aor_build_dir = os.path.join(tmpdir, f"optimized-routines-{AOR_VER}")
                        shutil.copy(os.path.join(aor_build_dir, "config.mk.dist"), os.path.join(aor_build_dir, "config.mk"))

                        # Update config.mk
                        config_path = os.path.join(aor_build_dir, "config.mk")
                        
                        # Read the existing config
                        with open(config_path, 'r') as f:
                            config_content = f.read()
                            
                        # Remove the strict -Werror flag that causes GCC 12 to fail on the benchmark
                        config_content = config_content.replace("-Werror ", "")
                        
                        # Write it back with our custom CFLAGS and SVE disabled
                        with open(config_path, 'w') as f:
                            f.write(config_content)
                            f.write(f"\nCFLAGS += {arch_gccflags(arch)}\n")
                            f.write("WANT_SVE_TESTS = 0\n")

                        cores = str(os.cpu_count() + 1)
                        run_cmd(["make", f"-j{cores}"], cwd=aor_build_dir)
                        if AOR_VER == "21.02":
                            shutil.move(os.path.join(aor_build_dir, "build", "lib", "libnetworkinglib.a"),
                                        os.path.join(aor_build_dir, "build", "lib", "libnetworking.a"))

                        os.makedirs(aor_path, exist_ok=True)
                        run_cmd(["make", f"prefix={aor_path}", "install"], cwd=aor_build_dir)

                        aor_template = os.path.join(repodir, "templates", "aor.lua.in")
                        with open(aor_template, 'r') as f:
                            aor_data = f.read()
                        aor_data = aor_data.replace("%AORVER%", AOR_VER)
                        aor_data = aor_data.replace("%SOFTWAREPREFIX%", installpath)

                        aor_mod_dir = os.path.join(installpath, "modules", "custom", "arm-optimized-routines")
                        os.makedirs(aor_mod_dir, exist_ok=True)
                        with open(os.path.join(aor_mod_dir, f"{AOR_VER}.lua"), 'w') as f:
                            f.write(aor_data)

            # System checks (gcc, lua, lzip)
            print("Checking dependencies...")
            req_tools = {"gcc": "GCC", "lua": "lua", "lzip": "lzip"}
            for cmd_name, tool_name in req_tools.items():
                print(f"Checking for {cmd_name}... ", end="")
                if not shutil.which(cmd_name):
                    print(f"not found. You will need {tool_name} for this, so install it please!")
                    sys.exit(1)
                print("found")

            for req in ["ansicolors", "posix"]:
                print(f"Looking for lua module {req}... ", end="")
                # Also adjusted lua check for Python < 3.7 compatibility
                lua_check = subprocess.run(
                    ["lua", "-e", f"require('{req}')"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True
                )
                if lua_check.returncode != 0:
                    print(f"not found. You will need lua module {req} for this.")
                    sys.exit(1)
                print("found")

            if not os.environ.get("LMOD_CMD"):
                print("Checking for Lmod... not found. Please install Lmod and/or make sure LMOD_CMD is set")
                sys.exit(1)

        # --- Install EasyBuild ---
        print(f"\nNow installing EasyBuild into temporary location {tmpdir}")
        run_cmd(["pip3", "install", "--prefix", tmpdir, "easybuild"])

        py_version = f"{sys.version_info.major}.{sys.version_info.minor}"
        scheme = sysconfig.get_preferred_scheme("prefix")
        svars = {"base": tmpdir, "platbase": tmpdir}
        eb_bin_path = sysconfig.get_path("scripts", scheme, svars)
        eb_lib_path = sysconfig.get_path("purelib", scheme, svars)

        env_updates = os.environ.copy()
        env_updates["PATH"] = f"{eb_bin_path}:{env_updates.get('PATH', '')}"
        env_updates["PYTHONPATH"] = f"{eb_lib_path}:{env_updates.get('PYTHONPATH', '')}"

        if run_cmd(["eb", "--version"], env=env_updates, capture_output=True).returncode != 0:
            print("eb --version failed. aborting")
            sys.exit(1)

        print(f"Installing EasyBuild from repo for stage(s) {', '.join(STAGES)} "
              f"and architecture(s) {', '.join(archs_here) or 'none'}")
        if not archs_here:
            print(f"No platform of this deployment matches hostname {hostname}; nothing to install here.")
            sys.exit(1)
        for stage in STAGES:
            for arch in archs_here:
                if os.uname().machine != BASE_ARCHS.get(arch):
                    print(f"Skipping Architecture {arch} (node has different basearch)")
                    continue

                print(f"Installing EasyBuild from stage {stage} for {arch}")

                stageyear = int(stage[:4])
                repostagedir = os.path.join(repodir, "Golden_Repo")
                if stageyear < 2022:
                    repostagedir = os.path.join(repodir, "Golden_Repo", stage)

                # Because module commands are shell functions, we need a shell wrapper to source and execute
                eb_version = STAGE_EB_VERSION[stage]
                # distro packages with 0.0.0 metadata would fail EB's Python sanity check
                unversioned = unversioned_python_pkgs()
                eb_opts = ""
                if unversioned:
                    eb_opts = f" --ignore-pip-unversioned-pkgs={','.join(unversioned)}"
                    print(f"Ignoring unversioned system Python packages: {', '.join(unversioned)}")
                shell_cmd = f"""
                . {installpath}/switch_stage.sh -q -s {stage} &&
                module use {installpath}/modules/system &&
                module use {installpath}/modules/devel &&
                export NOEBMODULE=yes &&
                module load Stages/{stage} Developers/InstallSoftware Architecture/{arch} &&
                eb e/EasyBuild/EasyBuild-{eb_version}.eb{eb_opts}
                """

                print(f"Loading {stage} modules to build EasyBuild {eb_version}")
                run_cmd(["bash", "-c", ". /etc/profile.d/lmod.sh\n" + shell_cmd], env=env_updates, cwd=repostagedir)

        print("Deployment sequence finished successfully.")

if __name__ == "__main__":
    main()
