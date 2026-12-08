"""Library module."""

import logging
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from functools import wraps
from typing import List, Optional, Set

import click
from debian.changelog import ChangeBlock, Changelog
from debian.debian_support import Version

from ubuntu_cloud_image_changelog.models import Change


def retry(_func=None, *, num_attempts: int = 5):
    def retry_inner(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            last_exception = ValueError("num_attempts < 0")
            for attempt in range(num_attempts):
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    last_exception = e
                time.sleep(attempt)
            raise last_exception

        return wrapper

    if _func is None:
        return retry_inner
    else:
        return retry_inner(_func)


@retry
def get_source_package_details(ubuntu, launchpad, lp_arch_series, binary_package_name, binary_package_version, ppas):
    # find the published binary for this series, binary_package_name
    # and binary_package_version
    source_package_name = None
    source_package_version = None
    archive = ubuntu.main_archive

    # Packages names might include an arch.
    # If so, that arch trumps the series arch.
    binary_package_name, _, binary_arch_name = binary_package_name.partition(":")
    if binary_arch_name and lp_arch_series.architecture_tag != binary_arch_name:
        lp_arch_series = lp_arch_series.distro_series.getDistroArchSeries(archtag=binary_arch_name)

    binaries = archive.getPublishedBinaries(
        exact_match=True,
        binary_name=binary_package_name,
        distro_arch_series=lp_arch_series,
        order_by_date=True,
        version=binary_package_version,
    )
    if len(binaries):
        # now get the source package name so we can get the changelog
        source_package_name = binaries[0].source_package_name
        source_package_version = binaries[0].source_package_version
    else:
        # search through the PPAs to see if this binary version was published
        # there.
        for ppa in ppas:
            ppa_owner, ppa_name = ppa.split("/")
            archive = launchpad.people[ppa_owner].getPPAByName(name=ppa_name)
            # using pocket "Release" when using a PPA ...'
            pocket = "Release"
            binaries = archive.getPublishedBinaries(
                exact_match=True,
                binary_name=binary_package_name,
                distro_arch_series=lp_arch_series,
                pocket=pocket,
                order_by_date=True,
                version=binary_package_version,
            )
            if len(binaries):
                # now get the source package name so we can get the changelog
                source_package_name = binaries[0].source_package_name
                source_package_version = binaries[0].source_package_version
    if not source_package_name or not source_package_version:
        raise click.ClickException(
            "Unable to find source package for {} {}".format(binary_package_name, binary_package_version)
        )
    return source_package_name, source_package_version


def arch_independent_package_name(package_name):
    # packages ending with ':amd64' or ':arm64' are special
    if package_name.endswith(":amd64") or package_name.endswith(":arm64"):
        package_name = package_name[:-6]
    return package_name


def _parse_cve_details(changelog_block, launchpad):
    changelog_block_cves = []
    for change in changelog_block:
        if "CVE" in change:
            cve_pos = [(m.start(), m.end()) for m in re.finditer(r"CVE-\d+-\d+", change)]
            for start, end in cve_pos:
                cve = change[start:end].strip()
                if cve not in [changelog_block_cve["cve"] for changelog_block_cve in changelog_block_cves]:
                    cve_details = {}
                    cve_details["cve"] = cve
                    cve_details["url"] = _get_cve_url(cve)
                    cve_details_lines = _get_cve_details(cve, launchpad)
                    cve_ubuntu_description = ""
                    cve_priority = "n/a"
                    cve_description = ""
                    cve_public_date = ""
                    for cve_details_line in cve_details_lines:
                        # only get the CVE description if the user has requested it
                        if not cve_ubuntu_description and cve_details_line.startswith("Ubuntu-Description:"):
                            # get the string in the line after the Ubuntu-Description: line
                            # while the next line is not 'Notes' keep appending to cve_description
                            while True:
                                next_line = next(cve_details_lines)
                                if next_line.startswith("Notes"):
                                    break
                                cve_ubuntu_description += next_line
                        if not cve_description and cve_details_line.startswith("Description:"):
                            # get the string in the line after the Description: line
                            # while the next line is not 'Notes' keep appending to cve_description
                            while True:
                                next_line = next(cve_details_lines)
                                if next_line.startswith("Ubuntu-Description:"):
                                    break
                                cve_description += next_line
                        if "Priority:" in cve_details_line:
                            cve_priority = cve_details_line.split("Priority:")[1].strip()
                        if "PublicDate:" in cve_details_line:
                            cve_public_date = cve_details_line.split("PublicDate:")[1].strip()

                    cve_details["cve_description"] = (
                        cve_ubuntu_description.lstrip() if cve_ubuntu_description else cve_description.lstrip()
                    )
                    cve_details["cve_priority"] = cve_priority
                    cve_details["cve_public_date"] = cve_public_date
                    changelog_block_cves.append(cve_details)
    return changelog_block_cves


def _get_cve_url(cve_number):
    """returns a url to CVE data from a cve number"""
    url = "https://ubuntu.com/security"
    return "{}/{}".format(url, cve_number)


@retry
def _get_cve_details(cve, launchpad=None):
    # download the cve details and parse so we can get the CVE description and the CVE priority
    cve_details_lines = []
    possible_cve_detail_locations = ["active", "retired", "ignored"]
    # git.launchpad.net rejects HTTPS connections that do not advertise ALPN,
    # and Python < 3.10 does not set ALPN protocols on SSLContext by default.
    ssl_context = ssl.create_default_context()
    ssl_context.set_alpn_protocols(["http/1.1"])
    for possible_cve_detail_location in possible_cve_detail_locations:
        try:
            cve_details_url = "https://git.launchpad.net/ubuntu-cve-tracker/plain/{}/{}".format(
                possible_cve_detail_location, cve
            )
            with urllib.request.urlopen(cve_details_url, context=ssl_context, timeout=30) as resp:
                cve_details_resp = resp.read().decode("utf-8")
            cve_details_lines = iter(cve_details_resp.splitlines())
            return cve_details_lines
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue  # Keep trying until we find the cve details
            raise
    return cve_details_lines


def parse_changelog(
    launchpad: object,
    to_changelog_filename: str,
    to_version: str,
    from_changelog_filename: Optional[str] = None,
    count: Optional[int] = 1,
    highlight_cves: bool = False,
):
    """
    Extract changelog entries not present in from_changelog
    but present in to_changelog

    The range of changelog entries returned will include all entries
    after version_low up to, and including, version_high.
    In case of any parsing issues a non-empty error message is returned to indicate the issue.
    """
    changelogs: List[Change] = []
    if not to_version or not to_changelog_filename:
        raise Exception("to_version and to_changelog_filename must be specified when parsing changelog")

    try:
        from_changelog_filename, to_changelog_filename, is_version_downgrade = check_version_downgrade(
            from_changelog_filename, to_changelog_filename
        )
        changelog_diff = get_changelog_diff(from_changelog_filename, to_changelog_filename, count)
        # The changelog blocks are in reverse order; we'll see high|to before low|from.
        for changelog_block in changelog_diff:
            if not changelog_block.changes():
                continue
            if (
                changelog_block.version
                and Version(changelog_block.version.full_version) > Version(to_version)
                and not is_version_downgrade
            ):
                logging.warning(
                    "Changelog block version {} is unexpectedly greater than to_version {}".format(
                        changelog_block.version.full_version, to_version
                    )
                )

            # Attempt to parse theCVEs referenced in the changelog entries
            cves = []
            if highlight_cves:
                cves = _parse_cve_details(changelog_block.changes(), launchpad)

            changelog_change = Change(
                package=changelog_block.package,
                version=str(changelog_block.version),
                urgency=changelog_block.urgency,
                distributions=changelog_block.distributions,
                launchpad_bugs_fixed=changelog_block.lp_bugs_closed,
                author=changelog_block.author,
                date=changelog_block.date,
                log=changelog_block.changes(),
                cves=cves,
            )
            changelogs.append(changelog_change)
            if count and len(changelogs) == count:
                break  # we have enough blocks now

        # log a warning if we have no changelog
        if not changelogs:
            logging.warning(
                "Unable to parse changelog diff from files {} to {}".format(
                    from_changelog_filename, to_changelog_filename
                )
            )
    except Exception as ex:
        logging.exception(ex)
        raise ex

    return is_version_downgrade, changelogs


def check_version_downgrade(from_changelog_filename, to_changelog_filename):
    is_version_downgrade = False
    if from_changelog_filename:
        with open(from_changelog_filename) as from_changelog, open(to_changelog_filename) as to_changelog:
            # Use changelog length to determine if there's been a version downgrade,
            # as using version comparison is not reliable, especially with some fips version schemes
            if os.fstat(from_changelog.fileno()).st_size > os.fstat(to_changelog.fileno()).st_size:
                is_version_downgrade = True
                from_changelog_filename, to_changelog_filename = to_changelog_filename, from_changelog_filename
    return from_changelog_filename, to_changelog_filename, is_version_downgrade


def get_changelog_diff(
    from_changelog_filename: Optional[str], to_changelog_filename: str, count: Optional[int]
) -> List[ChangeBlock]:
    """
    This function finds the version numbers present in to_changelog file
    but not in from_changelog file and returns a list of changelog blocks
    of those versions.
    """
    try:
        from_changelog_versions: Set[str] = set()
        changelog_diff: List[ChangeBlock] = []
        if from_changelog_filename:
            from_changelog_versions = set(get_versions_from_changelog(from_changelog_filename))

        with open(to_changelog_filename, "r") as to_changelog_file_ptr:
            parsed_to_changelog = Changelog(to_changelog_file_ptr.read())
            for changelog_block in parsed_to_changelog:
                if changelog_block._no_trailer == True:
                    logging.warning(f"Changelog block with no trailer found; omitting from diff: {changelog_block}")
                    continue
                if changelog_block.version.full_version not in from_changelog_versions:
                    changelog_diff += [changelog_block]
                if count and len(changelog_diff) == count:
                    break
        return changelog_diff

    except Exception as ex:
        logging.exception(ex)
        raise ex


def get_versions_from_changelog(changelog_filename: str) -> Set[str]:
    """
    Returns a set of all full_version strings in passed changelog
    """
    with open(changelog_filename, "r") as from_changelog_file_ptr:
        return {version.full_version for version in Changelog(from_changelog_file_ptr.read()).versions}


@retry
def get_changelog(
    launchpad,
    ubuntu,
    lp_series,
    cache_directory,
    source_package_name,
    source_package_version,
    ppas,
):
    """
    Download changelog for source / version and returns path to that
    :param launchpad: launchpad
    :param ubuntu: ubuntu
    :param lp_series: lp_series
    :param str source_package_name: Binary package name
    :param str source_package_version: Package version
    :param list ppas: List of possible ppas package installed from
    :raises Exception: If changelog file could not be downloaded
    :return: changelog file for source package & version
    :param str image_architecture: Architecture of the image which the manifest belongs to
    :rtype: str
    """

    cache_filename = "%s/changelog.%s_%s" % (
        cache_directory,
        source_package_name,
        source_package_version,
    )

    if os.path.isfile(cache_filename):
        logging.debug(
            "Using cached changelog for %s:%s",
            source_package_name,
            source_package_version,
        )
        return cache_filename

    package_version_in_archive_changelog = False
    package_version_in_ppa_changelog = False
    archive = ubuntu.main_archive

    # Get the published sources for this exact version
    sources = archive.getPublishedSources(
        exact_match=True,
        source_name=source_package_name,
        distro_series=lp_series,
        order_by_date=True,
        version=source_package_version,
    )
    with open(cache_filename, "wb") as cache_file:
        if len(sources):
            archive_changelog_url = sources[0].changelogUrl()

            _patched_archive_changelog_url = launchpad._root_uri.append(
                urllib.parse.urlparse(archive_changelog_url).path.lstrip("/")
            )

            archive_changelog = launchpad._browser.get(_patched_archive_changelog_url)

            if source_package_version in archive_changelog.decode("utf-8"):
                cache_file.write(archive_changelog)
                package_version_in_archive_changelog = True

        if not package_version_in_archive_changelog:
            # Attempt to get the changelog from any of the passed in PPAs instead
            for ppa in ppas:
                ppa_owner, ppa_name = ppa.split("/")
                archive = launchpad.people[ppa_owner].getPPAByName(name=ppa_name)
                # using pocket "Release" when using a PPA ...'
                pocket = "Release"
                sources = archive.getPublishedSources(
                    exact_match=True,
                    pocket=pocket,
                    source_name=source_package_name,
                    distro_series=lp_series,
                    order_by_date=True,
                    version=source_package_version,
                )
                if len(sources):
                    ppa_changelog_url = sources[0].changelogUrl()

                    _patched_ppa_changelog_url = launchpad._root_uri.append(
                        urllib.parse.urlparse(ppa_changelog_url).path.lstrip("/")
                    )

                    ppa_changelog = launchpad._browser.get(_patched_ppa_changelog_url)

                    if source_package_version in ppa_changelog.decode("utf-8"):
                        cache_file.write(ppa_changelog)
                        package_version_in_ppa_changelog = True
                        break  # no need to continue iterating the PPA list

        if not package_version_in_archive_changelog and not package_version_in_ppa_changelog:
            # can be found for this package and package version
            cache_file.write(
                "Unable to find changelog for srouce package {} "
                "version {}.".format(source_package_name, source_package_version).encode("utf-8")
            )

    return cache_filename
