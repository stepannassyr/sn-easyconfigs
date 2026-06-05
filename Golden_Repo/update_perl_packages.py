#!/usr/bin/env python3
import argparse
import pprint
import sys
import requests
import os

# We need to define these so the easyconfig doesn't complain during exec()
SOURCE_TGZ = ''
SOURCELOWER_TAR_GZ = ''
SYSTEM=''

def main(argv):
    parser = argparse.ArgumentParser(description="Checks perl packages in easyconfig for updates via MetaCPAN API")
    parser.add_argument('filename', metavar='easyconfig', nargs=1, help='EasyConfig file to be updated')
    args = parser.parse_args()

    eb_file = args.filename[0]
    print(f"Loading {eb_file}...")

    # Run the easyconfig like a python script to get exts_list
    eb_globals = {'SOURCE_TGZ': '', 'SOURCELOWER_TAR_GZ': '', 'SYSTEM': ''}
    try:
        exec(open(eb_file).read(), eb_globals, eb_globals)
    except Exception as e:
        print(f"Error parsing EasyConfig: {e}")
        sys.exit(1)

    exts_list = eb_globals.get('exts_list', [])
    if not exts_list:
        print("No exts_list found in the provided EasyConfig.")
        sys.exit(1)

    for i, package in enumerate(exts_list):
        # Prevent tuple overwrite bug: keep EasyBuild name separate from CPAN module name
        pkg_name = package[0]
        current_version = package[1]
        options = package[2]
        
        # Determine the actual CPAN module name to search for
        mod_name = options.get('modulename', pkg_name)
        
        print(f"\nChecking: {pkg_name} (Module: {mod_name}) | Current: {current_version}")

        # Use MetaCPAN API to get canonical download info
        api_url = f"https://fastapi.metacpan.org/v1/download_url/{mod_name}"
        response = requests.get(api_url)

        if response.status_code != 200:
            print(f"  -> WARNING: Could not find '{mod_name}' on MetaCPAN. Skipping.")
            continue

        data = response.json()
        latest_version = str(data.get('version', current_version))
        
        # MetaCPAN provides the full tarball URL. We just want the directory path.
        full_download_url = data.get('download_url', '')
        source_url = os.path.dirname(full_download_url)

        # Remove 'v' prefix if MetaCPAN adds it (e.g., v1.02 -> 1.02)
        if latest_version.startswith('v'):
            latest_version = latest_version[1:]

        # Update Version
        if latest_version != current_version:
            print(f"  -> Update found! {current_version} -> {latest_version}")
        else:
            print(f"  -> Up to date.")

        # Update Source URL (Handles Maintainer Changes seamlessly)
        if 'source_urls' in options and options['source_urls'][0] != source_url:
            print(f"  -> Maintainer/URL changed: {source_url}")
            options['source_urls'] = [source_url]

        # Strip the old checksum so EasyBuild is forced to generate a new one
        options.pop('checksums', None)

        # Reconstruct the tuple safely, preserving the original EasyBuild pkg_name
        exts_list[i] = (pkg_name, latest_version, options)

    print("\n" + "="*50)
    print("UPDATED EXTS_LIST (Copy & Paste this into your EasyConfig):")
    print("="*50 + "\n")
    
    if sys.version_info >= (3, 8):
        pprint.pprint(exts_list, indent=4, sort_dicts=False)
    else:
        pprint.pprint(exts_list, indent=4)

if __name__ == "__main__":
    main(sys.argv)
