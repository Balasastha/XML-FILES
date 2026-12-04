from __future__ import annotations

import re
import shutil
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

START_VERSION = "4.2.3"
END_VERSION = "4.7.0"
SERVER_ROOT = "https://autotest.ardupilot.org/Parameters"


@dataclass(frozen=True)
class VehicleDefinition:
    display_name: str
    versioned_folder: str | None
    current_folder: str
    output_folder: str


VEHICLES: tuple[VehicleDefinition, ...] = (
    VehicleDefinition("Copter", "Copter", "ArduCopter", "Copter"),
    VehicleDefinition("Plane", "Plane", "ArduPlane", "Plane"),
    VehicleDefinition("Rover", "Rover", "APMrover2", "Rover"),
    VehicleDefinition("Sub", "Sub", "ArduSub", "Sub"),
    VehicleDefinition("Tracker", "Tracker", "AntennaTracker", "Tracker"),
    VehicleDefinition("Blimp", None, "Blimp", "Blimp"),
)

OUTPUT_ROOT = Path("ArduPilotParameterMetadata")
OUTPUT_FILE_NAME = "apm.pdef.xml"
DOWNLOAD_CURRENT_FALLBACK = True
REQUEST_TIMEOUT_SECONDS = 60
RETRY_COUNT = 3
RETRY_DELAY_SECONDS = 2.0
DELAY_BETWEEN_DOWNLOADS_SECONDS = 0.25
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/150.0 Safari/537.36"
)


@dataclass
class VehicleDownloadResult:
    vehicle: str
    available_versions: list[str]
    downloaded_versions: list[str]
    existing_versions: list[str]
    failed_versions: list[str]
    current_downloaded: bool = False
    current_already_existed: bool = False
    error_message: str = ""


def parse_version(version_text: str) -> tuple[int, int, int]:
    parts = version_text.strip().split(".")
    if len(parts) != 3:
        raise ValueError(
            f"Invalid version '{version_text}'. Expected major.minor.patch."
        )
    try:
        major, minor, patch = (int(part) for part in parts)
    except ValueError as exc:
        raise ValueError(
            f"Invalid version '{version_text}'. All parts must be numbers."
        ) from exc
    if major < 0 or minor < 0 or patch < 0:
        raise ValueError("Version numbers cannot be negative.")
    return major, minor, patch


def version_is_in_range(version_text: str) -> bool:
    return (
        parse_version(START_VERSION)
        <= parse_version(version_text)
        <= parse_version(END_VERSION)
    )


def get_versioned_index_url(vehicle: VehicleDefinition) -> str:
    if vehicle.versioned_folder is None:
        raise ValueError(f"{vehicle.display_name} has no versioned folder.")
    return f"{SERVER_ROOT}/versioned/{vehicle.versioned_folder}/"


def get_versioned_xml_url(vehicle: VehicleDefinition, version: str) -> str:
    return (
        f"{get_versioned_index_url(vehicle)}"
        f"stable-{version}/apm.pdef.xml"
    )


def get_current_xml_url(vehicle: VehicleDefinition) -> str:
    return f"{SERVER_ROOT}/{vehicle.current_folder}/apm.pdef.xml"


def create_request(url: str) -> urllib.request.Request:
    return urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": (
                "text/html,application/xhtml+xml,"
                "application/xml;q=0.9,*/*;q=0.8"
            ),
        },
    )


def download_text(url: str) -> str:
    request = create_request(url)
    with urllib.request.urlopen(
        request, timeout=REQUEST_TIMEOUT_SECONDS
    ) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def remove_file_safely(file_path: Path) -> None:
    try:
        if file_path.exists():
            file_path.unlink()
    except OSError:
        pass


def remove_empty_folder_safely(folder: Path) -> None:
    try:
        if folder.exists() and not any(folder.iterdir()):
            folder.rmdir()
    except OSError:
        pass


def is_valid_parameter_xml(file_path: Path) -> bool:
    try:
        if not file_path.exists() or file_path.stat().st_size < 1000:
            return False
        with file_path.open("rb") as stream:
            beginning = stream.read(1500).lower()
        if b"<html" in beginning:
            return False
        if b"<?xml" not in beginning and b"<paramfile" not in beginning:
            return False
        ET.parse(file_path)
        return True
    except (ET.ParseError, OSError):
        return False


def download_file(url: str, destination: Path) -> bool:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_file = Path(str(destination) + ".download")
    remove_file_safely(temporary_file)

    for attempt in range(1, RETRY_COUNT + 1):
        try:
            print(f"      Attempt {attempt}/{RETRY_COUNT}")
            request = create_request(url)
            with urllib.request.urlopen(
                request, timeout=REQUEST_TIMEOUT_SECONDS
            ) as response:
                status_code = getattr(response, "status", 200)
                if status_code != 200:
                    print(f"      HTTP status: {status_code}")
                    continue
                content_type = response.headers.get("Content-Type", "").lower()
                if "text/html" in content_type:
                    print("      Server returned HTML, not XML.")
                    continue
                with temporary_file.open("wb") as output:
                    shutil.copyfileobj(response, output)

            if not is_valid_parameter_xml(temporary_file):
                print("      Invalid or incomplete XML received.")
                remove_file_safely(temporary_file)
                continue

            temporary_file.replace(destination)
            return True

        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                print("      File not found on server.")
                break
            print(f"      HTTP error: {exc.code} {exc.reason}")
        except urllib.error.URLError as exc:
            print(f"      Network error: {exc.reason}")
        except TimeoutError:
            print("      Request timed out.")
        except OSError as exc:
            print(f"      File error: {exc}")

        if attempt < RETRY_COUNT:
            time.sleep(RETRY_DELAY_SECONDS)

    remove_file_safely(temporary_file)
    return False


def discover_available_versions(vehicle: VehicleDefinition) -> list[str]:
    if vehicle.versioned_folder is None:
        return []

    index_url = get_versioned_index_url(vehicle)
    print(f"  Reading version index: {index_url}")
    html = download_text(index_url)
    pattern = re.compile(
        r'href=["\']stable-(\d+\.\d+\.\d+)/?["\']',
        re.IGNORECASE,
    )
    discovered = {match.group(1) for match in pattern.finditer(html)}
    versions = [version for version in discovered if version_is_in_range(version)]
    versions.sort(key=parse_version)
    return versions


def get_version_destination(
    vehicle: VehicleDefinition, version: str
) -> Path:
    return (
        OUTPUT_ROOT
        / vehicle.output_folder
        / version
        / OUTPUT_FILE_NAME
    )


def get_current_destination(vehicle: VehicleDefinition) -> Path:
    return (
        OUTPUT_ROOT
        / vehicle.output_folder
        / "current"
        / OUTPUT_FILE_NAME
    )


def download_version(
    vehicle: VehicleDefinition, version: str
) -> tuple[bool, bool]:
    destination = get_version_destination(vehicle, version)

    if is_valid_parameter_xml(destination):
        print(f"    [EXISTS] {vehicle.display_name} {version}")
        print(f"      {destination.resolve()}")
        return True, True

    url = get_versioned_xml_url(vehicle, version)
    print(f"    [DOWNLOAD] {vehicle.display_name} {version}")
    print(f"      {url}")
    success = download_file(url, destination)

    if success:
        size_mb = destination.stat().st_size / (1024 * 1024)
        print(f"      Saved: {destination.resolve()}")
        print(f"      Size: {size_mb:.2f} MB")
    else:
        print(f"      Failed: {vehicle.display_name} {version}")
        remove_empty_folder_safely(destination.parent)

    return success, False


def download_current(vehicle: VehicleDefinition) -> tuple[bool, bool]:
    destination = get_current_destination(vehicle)

    if is_valid_parameter_xml(destination):
        print(f"    [EXISTS] {vehicle.display_name} current/latest")
        print(f"      {destination.resolve()}")
        return True, True

    url = get_current_xml_url(vehicle)
    print(f"    [DOWNLOAD] {vehicle.display_name} current/latest")
    print(f"      {url}")
    success = download_file(url, destination)

    if success:
        size_mb = destination.stat().st_size / (1024 * 1024)
        print(f"      Saved: {destination.resolve()}")
        print(f"      Size: {size_mb:.2f} MB")
    else:
        print(f"      Failed: {vehicle.display_name} current/latest")
        remove_empty_folder_safely(destination.parent)

    return success, False


def process_vehicle(vehicle: VehicleDefinition) -> VehicleDownloadResult:
    result = VehicleDownloadResult(
        vehicle=vehicle.display_name,
        available_versions=[],
        downloaded_versions=[],
        existing_versions=[],
        failed_versions=[],
    )

    print()
    print("=" * 78)
    print(f"VEHICLE: {vehicle.display_name}")
    print("=" * 78)

    if vehicle.versioned_folder is not None:
        try:
            result.available_versions = discover_available_versions(vehicle)
            if result.available_versions:
                print(
                    f"  Found {len(result.available_versions)} "
                    "version(s) in range:"
                )
                print("  " + ", ".join(result.available_versions))
                total = len(result.available_versions)

                for index, version in enumerate(
                    result.available_versions, start=1
                ):
                    print()
                    print(f"  Version {index}/{total}")
                    success, existed = download_version(vehicle, version)
                    if success and existed:
                        result.existing_versions.append(version)
                    elif success:
                        result.downloaded_versions.append(version)
                    else:
                        result.failed_versions.append(version)
                    time.sleep(DELAY_BETWEEN_DOWNLOADS_SECONDS)
            else:
                print("  No versioned folders found in the requested range.")

        except urllib.error.HTTPError as exc:
            result.error_message = (
                f"Version index HTTP error: {exc.code} {exc.reason}"
            )
            print(f"  {result.error_message}")
        except urllib.error.URLError as exc:
            result.error_message = f"Version index network error: {exc.reason}"
            print(f"  {result.error_message}")
        except Exception as exc:
            result.error_message = f"Version index error: {exc}"
            print(f"  {result.error_message}")
    else:
        print("  No official versioned directory is configured for this vehicle.")

    if DOWNLOAD_CURRENT_FALLBACK:
        print()
        success, existed = download_current(vehicle)
        result.current_downloaded = success and not existed
        result.current_already_existed = success and existed

    return result


def write_report(results: list[VehicleDownloadResult]) -> Path:
    report_file = OUTPUT_ROOT / "download_report.txt"
    lines: list[str] = [
        "ArduPilot parameter XML download report",
        "=======================================",
        "",
        f"Requested version range: {START_VERSION} to {END_VERSION}",
        f"Output filename: {OUTPUT_FILE_NAME}",
        f"Server root: {SERVER_ROOT}",
        "",
    ]

    total_available = 0
    total_downloaded = 0
    total_existing = 0
    total_failed = 0

    for result in results:
        total_available += len(result.available_versions)
        total_downloaded += len(result.downloaded_versions)
        total_existing += len(result.existing_versions)
        total_failed += len(result.failed_versions)

        lines.extend(
            [
                f"Vehicle: {result.vehicle}",
                "-" * (len(result.vehicle) + 9),
                "Available versions: "
                + (", ".join(result.available_versions) or "None"),
                "Downloaded versions: "
                + (", ".join(result.downloaded_versions) or "None"),
                "Already existing versions: "
                + (", ".join(result.existing_versions) or "None"),
                "Failed versions: "
                + (", ".join(result.failed_versions) or "None"),
                f"Current/latest downloaded: {result.current_downloaded}",
                (
                    "Current/latest already existed: "
                    f"{result.current_already_existed}"
                ),
                f"Error: {result.error_message or 'None'}",
                "",
            ]
        )

    lines.extend(
        [
            "Overall totals",
            "--------------",
            f"Available versioned files: {total_available}",
            f"New versioned downloads: {total_downloaded}",
            f"Existing versioned files: {total_existing}",
            f"Failed versioned downloads: {total_failed}",
            "",
        ]
    )

    report_file.write_text("\n".join(lines), encoding="utf-8")
    return report_file


def main() -> int:
    print("=" * 78)
    print("ArduPilot All-Vehicle Parameter XML Downloader")
    print("=" * 78)
    print(f"Version range: {START_VERSION} to {END_VERSION}")
    print("Vehicles: " + ", ".join(v.display_name for v in VEHICLES))
    print(f"Output folder: {OUTPUT_ROOT.resolve()}")
    print(f"Saved filename: {OUTPUT_FILE_NAME}")

    try:
        start = parse_version(START_VERSION)
        end = parse_version(END_VERSION)
        if start > end:
            raise ValueError("START_VERSION cannot be greater than END_VERSION.")

        OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
        results = [process_vehicle(vehicle) for vehicle in VEHICLES]
        report_file = write_report(results)

        total_downloaded = sum(len(r.downloaded_versions) for r in results)
        total_existing = sum(len(r.existing_versions) for r in results)
        total_failed = sum(len(r.failed_versions) for r in results)
        current_downloaded = sum(1 for r in results if r.current_downloaded)
        current_existing = sum(
            1 for r in results if r.current_already_existed
        )

        print()
        print("=" * 78)
        print("DOWNLOAD PROCESS COMPLETED")
        print("=" * 78)
        print(f"New versioned downloads: {total_downloaded}")
        print(f"Existing versioned files: {total_existing}")
        print(f"Failed versioned downloads: {total_failed}")
        print(f"New current/latest downloads: {current_downloaded}")
        print(f"Existing current/latest files: {current_existing}")
        print(f"Output folder:\n{OUTPUT_ROOT.resolve()}")
        print(f"Report:\n{report_file.resolve()}")

        any_success = any(
            r.downloaded_versions
            or r.existing_versions
            or r.current_downloaded
            or r.current_already_existed
            for r in results
        )
        return 0 if any_success else 1

    except ValueError as exc:
        print(f"Configuration error: {exc}")
        return 1
    except KeyboardInterrupt:
        print("\nDownload cancelled by user.")
        return 1
    except Exception as exc:
        print(f"Unexpected error: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())