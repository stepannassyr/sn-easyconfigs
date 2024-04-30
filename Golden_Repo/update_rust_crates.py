#!/usr/bin/env python
import re
import argparse
import pprint
import gzip
import sys
import requests
import os
import json

# We need to define these so the easyconfig doesn't complain
SOURCE_TGZ=''
SOURCE_TAR_GZ=''
SOURCELOWER_TAR_GZ=''

def version_lt(v1, v2):
    ver1_comp = [int(v) for v in v1.split(".")]
    ver2_comp = [int(v) for v in v2.split(".")]

    assert(len(ver1_comp) == 3)
    assert(len(ver2_comp) == 3)

    ver1 = sum([(1000**i)*v for i,v in enumerate(reversed(ver1_comp))])
    ver2 = sum([(1000**i)*v for i,v in enumerate(reversed(ver2_comp))])

    return ver1 < ver2


def get_crate_index(name:str):
    name = name.lower()
    subdir = ''
    if len(name) >= 4:
        subdir = f"{name[0:2]}/{name[2:4]}/"
    elif len(name) == 1:
        subdir = '1/'
    elif len(name) == 2:
        subdir = '2/'
    elif len(name) == 3:
        subdir = f"3/{name[0]}/"

    crate_url = "https://index.crates.io/"+subdir+name
    print(f"Reading from {crate_url}")

    crate_index = requests.get(crate_url).content.decode("utf-8").splitlines()

    return crate_index

def main(argv):
    parser = argparse.ArgumentParser("Checks rust crates in easyconfig for updates and prints a list to be replace crates with")
    parser.add_argument('filename', metavar='easyconfig', nargs=1, help='EasyConfig file to be updated')

    args = parser.parse_args()

    print(args.filename[0])

    # Run the easyconfig like a python script. Purpose: get exts_list from easyconfig
    exec(open(args.filename[0]).read(), globals(), globals())
    for i,package in enumerate(crates):
        name = package[0]
        vold = package[1]

        crate_index = get_crate_index(name)
        print(f"Crate {name}, current version {vold}")
        vupgrade = vold
        for crate in crate_index:
            crate_json = json.loads(crate)
            if crate_json['yanked']:
                continue
            vnew = crate_json['vers']
            try:
                if version_lt(vold,vnew):
                    vupgrade = vnew
            # probably something like 0-alpha
            except ValueError:
                continue
        if version_lt(vold,vupgrade):
            print(f"Will upgrade crate {name} from {vold} to {vupgrade}")
            crates[i] = (name, vupgrade)
        print("===========================================")

    if sys.version_info >= (3,8):
        pprint.pprint(crates,indent=4,sort_dicts=False)
    else:
        pprint.pprint(crates,indent=4)
   
if __name__ == "__main__":
    main(sys.argv)
