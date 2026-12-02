#!/usr/bin/python3
# bundle.py - bundle MacOS GnuPG image for distribution
# Copyright (C) 2026 g10 Code GmbH
#
# Software engineering by Thomas Friedrichsmeier <thomas.friedrichsmeier@gnupg.com>
#
# This file is part of Gpg4win.
#
# Gpg4win is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# Gpg4win is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: GPL-2.0+

# This script is meant to handle all steps of creating a complete MAC .dmg bundle, i.e.
# - moving files to the correct layout (see https://doc.qt.io/qt-6/macos-deployment.html)
# - checking all library dependencies
#   - making sure all deps are either system provided or in the bundle
#   - adjusting library paths (install_name_tool)
# (- checking strings for mentions of build path?)
# - notarization -> TODO
# - creating dmg -> TODO: still very basic
#
# Some pointers to similar tools that do not quite meet our needs:
# macdeployqt - https://doc.qt.io/qt-6/macos-deployment.html#macdeploy
# KDE craft - https://invent.kde.org/packaging/craft/-/blob/master/bin/Packager/MacBasePackager.py?ref_type=heads
#
# This script is not yet complete
#
# Note: MacOS 26.05 comes with Python 3.9, so we definitely don't want to
#       target a later Python, for now. That means, no Path.walk(), among other things.

from itertools import chain
from pathlib import Path
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

def error(message: str):
    print(message)
    exit(1)

# wrapper around subprocess.run().check_returncode() to print useful info in case of error
def runCommand(processAndArgs: list):
    result = subprocess.run(processAndArgs, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if result.returncode:
        print(f"Error: {' '.join(list(map(str, processAndArgs)))} exited with code {result.returncode}. Output:")
        print(result.stdout)
        exit(1)

def moveFilesToDestination():
    # Some packages (importantly kleopatra, okular) install (some of) their files to DESTDIR/Applications.
    # We need to copy those, but also the files from DESTDIR/pkgs (we go through DESTDIR/pkgs rather than
    # DESTIR/* to allow easier filtering by package -> see destination().
    files = chain((srcPrefix / 'Applications').rglob('*'), (srcPrefix / "pkgs").rglob('*'))
    for f in files:
        dest = destination(f)
        if dest == None:
            if not f.is_dir():
                print(f"Skipping {f}")
        else:
            (bundleDir / dest).parent.mkdir(parents=True, exist_ok=True)
            if f.is_symlink():
                target = f.readlink()
                if target.is_absolute():
                    error(f"Cannot handle absolute symlink {f}->{target}")
                if (bundleDir / dest).is_symlink():
                    if str(os.readlink(bundleDir / dest)) != str(target):
                        error(f"conflicting symlink {f} -> {target} or {os.readlink(bundleDir / dest)}")
                else:
                    destdir = Path(dest).parent
                    # not using Path.resolve(): We don't want to resolve symlinks / drive aliases, here, only simplify ../
                    origresolved = Path(os.path.normpath(str(f.parent / target)))
                    dest2 = Path(destination(origresolved))
                    print(f"symlink {dest} -> {dest2} (was: {f} -> {target} aka {origresolved})")
                    (bundleDir / dest).symlink_to(relativeTo(dest2, destdir))
            elif f.is_file():
                print(f"Copying {f} -> {dest}")
                shutil.copy2(f, bundleDir / dest)
                if isBinary(bundleDir / dest):
                    checkAndPatchDependencies(bundleDir / dest, f)


# map source filename to destination
# input and output are relative to prefix
# return value may be None, signaling to drop
def destination(absFilePath: Path) -> str:
    if absFilePath.is_relative_to(srcPrefix / "pkgs"):
        # files from pkgs subdir
        filePath = absFilePath.relative_to(srcPrefix / "pkgs")
        package = filePath.parts[0].split('-')[0]
        fileName = str(filePath.relative_to(filePath.parts[0]))
    else:
        # file from Applications and RPATH values
        filePath = absFilePath.relative_to(srcPrefix)
        package = ""
        fileName = str(filePath)

    if package in ["bison", "cmake", "meson", "ninja", "qttools", "extra-cmake-modules"]:
        # purely build depends
        return None
    elif package in ["gettext", "qtbase", "jpeg", "pcre2", "iconv"] and fileName.startswith("bin"):
        # additional tools we do not need
        return None
    # elif package in ["poppler"] and fileName.startswith("bin"):
    # poppler tools (pdf*) are not used by anything in the package, but might be nice to have.
    # Safe to move around, if needs be.
    #    return None
    elif package == "okular" and re.search(r"okularGenerator_(?!poppler).*so$", fileName) != None:
        # in okular strip anything not strictly PDF related
        return None
    elif fileName.startswith("libexec") and package != "gnupg":
        return None
    elif package == "qtbase" and "objects-Release" in fileName:
        return None # unused Qt cruft that makes codesign unhappy
    elif fileName.startswith(tuple(["cmake", "include", "mkspecs", "lib/cmake", "lib/pkgconfig"])):
        return None
    elif fileName.endswith(tuple([".a", ".la"])):
        return None
    elif fileName.startswith("Applications"):
        if '/Contents/' in fileName:
            stripped = re.sub(r'Applications/[^/]*/Contents/', '', fileName) # strip Application/xyz/Contents
            # FIXME: Fix bundle location of apple mail plugin. It needs its own Info.plist, which would conflict with the main one
            if fileName.startswith("Applications/GPGMail.app"): # and not 'LaunchAgents/' in fileName:
                return "Helpers/GPGMail.app/Contents/" + stripped
            # FIXME: apple mail plugin files are present twice in the install folder. Strip the copy
            elif "GPGMail" in fileName:
                return None
            elif fileName.startswith("Applications/okular.app"):
                return "Helpers/Okular.app/Contents/" + stripped
            elif fileName.startswith("Applications/kleopatra.app"):
                return "Helpers/Kleopatra.app/Contents/" + stripped
            elif fileName.startswith("Applications/gpgol-client.app"):
                return "Helpers/GpgOLweb.app/Contents/" + stripped
            # FIXME: crude temporary solution to make ministarts Info.plist the primary (only) one
            if stripped == "Info.plist" and not fileName.startswith("Applications/ministart"):
                error(f"{fileName} should be moved to a dedicated sub-bundle!")
            return stripped
        return None
    else:
        # moveList essentially as in KDE craft
        moveList = [
            ("lib/plugins", "PlugIns"),
            ("plugins", "PlugIns"),
            ("share", "Resources"),
            ("qml", "Resources/qml"),
            ("translations", "Resources/Translations"),
            ("bin", "MacOS"),
            ("libexec", "MacOS"),
            ("lib/libexec", "MacOS"),
            ("lib", "Frameworks"),
            ("etc/xdg", "Resources"), # libkleopatrarc
            ("etc", "Resources")
        ]
        for (src, dest) in moveList:
            if (fileName.startswith(src + '/')) and fileName != src:
                return fileName.replace(src, dest, 1)
    return None


# isBinary() copied (stripped down) from KDE craft:
def isBinary(fileName: Path) -> bool:
    # https://en.wikipedia.org/wiki/List_of_file_signatures
    MACH_O_64_signature = b"\xCF\xFA\xED\xFE"

    suffix = fileName.suffix.lower()
    if fileName.is_symlink() or fileName.is_dir():
        return False

    if ".dSYM/" in str(fileName):
        return False
    if suffix in {".so", ".dylib"}:
        return True
    if os.access(fileName, os.X_OK):
        with fileName.open("rb") as f:
            return f.read(len(MACH_O_64_signature)) == MACH_O_64_signature
    return False


def getRPaths(file: Path):
    lines = subprocess.run(["otool", "-l", file], text=True, capture_output=True).stdout.split('\n')
    rpaths = []
    for i in range(len(lines)):
        if lines[i].strip() == "cmd LC_RPATH":
            for j in range(i, (i+4)):
                if (lines[j].strip().startswith("path")):
                    rpaths.append(lines[j].strip().split(' ')[1])
                    break
    return rpaths


def checkAndPatchDependencies(file: Path, origin: Path):
    # strip all rpaths, these mostly point to our build dirs, or are plain wrong
    # we'll still be using them to try to look up required dependencies, here
    # (which we'll then reference without resorting to rpath)
    rpaths = getRPaths(origin)
    for rpath in rpaths:
        runCommand(["install_name_tool", "-delete_rpath", rpath, file])
    rpaths.append(srcPrefix / 'lib')

    # If this is a library, fix its library id, otherwise consumers may
    # not be able to load it, even with the correct path
    libid = ""
    lines = subprocess.run(["otool", "-D", str(file)], text=True, capture_output=True).stdout.split('\n')
    if len(lines) > 1:
        libid = lines[1].strip()
        if libid != "":
            print(f"Adjusting libid on {file} from {libid} to {os.path.basename(libid)}")
            runCommand(["install_name_tool", "-id", os.path.basename(libid), file])
            libid = os.path.basename(libid)

    # find and fix all references to libs this binary depends on
    deplines = subprocess.run(["otool", "-L", file], text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.split('\n')
    for depline in deplines:
        dep = depline.strip().split(' (')[0]  # otool -L gives '     <filename> (<version info>)'
        olddep = dep
        if dep == "" or dep == libid or dep == str(file) + ":":
            continue
        if (dep.startswith('/')):
            if (Path(dep).is_relative_to(srcPrefix)):
                dep = destination(Path(dep))
            else:
                # Absolute external system dep -> leave alone
                if not (dep.startswith('/usr/lib') or dep.startswith('/System/Library')):
                    error(f"{file} depends on external library {dep}")
                continue
        elif (dep.startswith('@executable_path')):
            # Probably we do not have this, anywhere?
            # If you hit this, you probably tried running macdeployqt
            error(f"dep {dep} in {file} is not handled")
        elif (dep.startswith('@rpath')):
            found = False
            for rpath in rpaths:
                candidate = Path(dep.replace('@rpath', str(rpath)))
                if (candidate.exists()):
                    print(f"resolving rpath {dep} to {candidate} to {destination(candidate)}")
                    dep = destination(candidate)
                    found = True
                    break
            if not found:
                error(f"unresolvable rpath {dep} in {file}")
        elif (dep.startswith('@loader_path')):
            dep = dep.replace('@loader_path', '.')
        else:
            error(f"unexpected relative dependency {dep}")

        # For now, we make everything absolute: safest option
        # to cover loading from any binary, and we don't support
        # a movable installation, anyway (so far)
        dep = str((bundleDir / dep).absolute()).replace(str(destPrefix), '')
        print(f"fixing dep {olddep} -> {dep}")
        runCommand(["install_name_tool", "-change", olddep, dep, file])

    # Check code signature: If the binary had one, and we made any modification, above, we'll have to re-sign
    checkResignBinary(file)


def checkResignBinary(file: Path, deep=False):
    res = subprocess.run(["codesign", "-v", file])
    if res.returncode != 0 and os.getenv("CODESIGN_ID"):
        print(f"Code signature no longer valid on {file} - updating.")
        runCommand(["codesign", "-f", "--preserve-metadata=identifier,entitlements", "--verbose=10", "-s", os.getenv("CODESIGN_ID")] + (["--deep"] if deep else []) + [file])


# shorthand to check for existence of given path, and return it
def requiredPath(path: Path):
    if not path.exists():
        print(f"Required path {path} does not exist")
        exit(1)
    return path


def modifyPlist(file: Path, values: dict):
    with file.open('r') as f:
        lines = f.readlines()
        for key, value in values.items():
            found = False
            for i, line in enumerate(lines):
                if ('<key>' + key + '</key>') in line:
                    lines[i+1] = '\t' + value + '\n'
                    found = True
                    break
            if not found:
                print(f"No key {key} in {str(path)}")
                exit(1)
    with file.open('w') as f:
        f.writelines(lines)


# NOTE: Python 3.9 -> no walk_up parameter in Path.relative_to()
def relativeTo(target: Path, base: Path):
    relpath = ""
    while not target.is_relative_to(base):
        base = base.parent
        relpath += "../"
    return Path(relpath) / target.relative_to(base)


def createStub(target: Path, stubname: Path):
    target = requiredPath(target)
    relpath = relativeTo(target, stubname.parent)

    print(f"Creating stub for {relpath} at {target}")
    with stubname.open('w') as stub:
        stub.write("#!/bin/sh\n")
        stub.write(f'`dirname "$0"`/{relpath} "$@"\n')
    stubname.chmod(stubname.stat().st_mode | stat.S_IEXEC)


def finalizeBundle():
    primaryBin = requiredPath(bundleDir / 'MacOS/ministartqt')
    # a non-empty CFBundleIdentifier is needed to make some things work - importantly native file dialogs
    # in theory this could also be set via cmake in kleopatra/okular etc.
    modifyPlist(requiredPath(bundleDir / 'Info.plist'), {
                "CFBundleIdentifier": "<string>org.gnupg.gnupg4mac</string>",
                "CFBundleExecutable": f"<string>{primaryBin.name}</string>",
                "CFBundleName": "<string>Gpg4Mac</string>",
                "CFBundleIconFile": f"<string>{requiredPath(bundleDir / 'Resources/sc-apps-gnupg_stylized.icns').name}</string>"
                })
    modifyPlist(requiredPath(bundleDir / 'Helpers/Kleopatra.app/Contents/Info.plist'), {
                "CFBundleIdentifier": "<string>org.gnupg.gnupg4mac.kleopatra</string>",
                "CFBundleName": "<string>Kleopatra</string>"}) # FIXME: This should be set upstream in Kleopatra
    modifyPlist(requiredPath(bundleDir / 'Helpers/Okular.app/Contents/Info.plist'), {
                "CFBundleIdentifier": "<string>org.gnupg.gnupg4mac.okular</string>"})
    modifyPlist(requiredPath(bundleDir / 'Helpers/GpgOLweb.app/Contents/Info.plist'), {
                "CFBundleIdentifier": "<string>org.gnupg.gnupg4mac.gpgol-web</string>"})

    # non-gpg binaries used by kleopatra/okular (the gpg ones are found via libkleo -> compiled in paths)
    createStub(bundleDir / 'MacOS/paperkey', bundleDir / 'Helpers/Kleopatra.app/Contents/MacOS/paperkey')
    createStub(bundleDir / 'Helpers/Kleopatra.app/Contents/MacOS/kleopatra', bundleDir / 'Helpers/Okular.app/Contents/MacOS/kleopatra')
    createStub(bundleDir / 'Helpers/Kleopatra.app/Contents/MacOS/kleopatra', bundleDir / 'Helpers/GpgOLweb.app/Contents/MacOS/kleopatra')

    # fix kleopatra icon
    iconsDir = requiredPath(bundleDir / 'Resources/icons')
    goodIcon = requiredPath(iconsDir / 'hicolor/scalable/apps/kleopatra.svg')
    icons = chain(iconsDir.rglob('kleopatra.svg'), iconsDir.rglob('kleopatra-symbolic.svg'))
    for icon in icons:
        if icon != goodIcon:
            print(f"Replacing {str(icon)}")
            icon.unlink()
            shutil.copy2(goodIcon, icon)

    checkResignBinary(primaryBin, True)
    # This always fails in staging path due to absolute paths pointing to /Applications.
    # However, it is a good idea to run this manually, after installation. We should consider some auto-check, here.
    # runCommand(["codesign", "verify", "strict", "deep", "verbose=20", str(bundleDir.parent)])


def createDMG(stagingFolder: Path, imageName: str, versionString: str, outdir: Path):
    # To avoid extra dependencies and / or osascript hacks, we use a very simple
    # approach to DMG styling, borrowed from:
    # https://github.com/remko/fancy-dmg/blob/master/Makefile
    # The idea is essentially to create a template dmg, once, then simply
    # copy in the new files. The template dmg can be styled, manually.
    print("Creating dmg")
    sys.stdout.flush()
    if not os.path.exists(outdir):
        outdir.mkdir(parents=True)
    dirName = imageName + '.app'
    outfile = Path(outdir / (imageName + "-" + versionString + ".dmg"))
    templateFile = Path(outdir / (imageName + ".template.dmg"))
    if os.path.exists(outfile):
        os.remove(outfile)
    if not os.path.exists(templateFile):
        print(f"No DMG template found at {templateFile}. For a fancier installer, run create_installer_template.sh in a graphical session.")
        dummy = tempfile.TemporaryDirectory()
        (Path(dummy.name) / dirName).mkdir()
        (Path(dummy.name) / "Applications").symlink_to(Path("/Applications"))
        runCommand(["hdiutil", "create", "-fs", "HFSX", "-layout", "SPUD", "-size", "1000000k", templateFile, "-srcfolder", dummy.name, "-format", "UDZO", "-volname", imageName])
        dummy.cleanup()

    # attach a RW shadow copy of the template, and copy over files
    mountPoint = f"/Volumes/{imageName}.staging"
    print(f"Attaching DMG template at {mountPoint}")
    runCommand(["hdiutil", "attach", templateFile, "-noautoopen", "-shadow", "-mountpoint", mountPoint, "-quiet"])
    print(f"Copying Files")
    runCommand(["cp", "-R", str(stagingFolder / 'Applications' / dirName), mountPoint])
    print(f"Setting volume icon")
    runCommand(["cp", "-R", str(requiredPath(bundleDir / 'Resources/sc-apps-gnupg_stylized.icns')), str(Path(mountPoint) / '.VolumeIcon.icns')])
    runCommand(["SetFile", "-c", "icnC", str(Path(mountPoint) / '.VolumeIcon.icns')])
    runCommand(["SetFile", "-a", "C", mountPoint])
    runCommand(["hdiutil", "detach", mountPoint])

    print(f"Converting to compressed image")
    runCommand(["hdiutil", "convert", templateFile, "-shadow", "-format", "UDZO", "-imagekey", "zlib-level=9", "-o", outfile])
    os.remove(Path(str(templateFile) + ".shadow"))
    return outfile

# Steps to do:
# - Copy all files to their final destination (relative to a staging dir)
# - Fix up all library ids
# - remove rpaths (mostly broken)
# - Fix up all library references
# - strip -> TODO
# - package into DMG
# - notarize -> TODO (for some hints see macdeployqt docs)

srcPrefix = Path(sys.argv[1])
imageName = sys.argv[2]
versionString = sys.argv[3]
outDir = Path(sys.argv[4])

stagingDir = tempfile.TemporaryDirectory(prefix="tmp_staging", dir=srcPrefix)
destPrefix = Path(stagingDir.name)
bundleDir = (destPrefix / 'Applications' / (imageName + '.app') / 'Contents')

moveFilesToDestination()
# purgeUnusedLibs()
# stripBinaries()
finalizeBundle()
outFile = createDMG(destPrefix, imageName, versionString, outDir)
stagingDir.cleanup()
print(f"DMG created at {outFile}")
# signAndNotarize()
