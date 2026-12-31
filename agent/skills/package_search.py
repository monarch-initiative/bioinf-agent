"""
PackageSearch — find the correct install info for a bioinformatics package.

Strategy (in order):
  1. Query anaconda.org REST API for the package in bioconda, then conda-forge
  2. Fall back to `conda search` subprocess if the API is unreachable
  3. Query PyPI if not found in conda
  4. Return structured info: channel, version, install spec, what the tool does
"""

import json
import platform
import subprocess
from typing import Any

import requests

from agent.skills.outcomes import broke, refused


#: Anaconda's `defaults` channel is not searched: its terms of service ask a paid licence
#: of larger organizations, and no install here draws on it (`config/agent_config.yaml`).
CHANNEL_PRIORITY = ["bioconda", "conda-forge"]
ANACONDA_API = "https://api.anaconda.org/package/{channel}/{package}"
PYPI_API = "https://pypi.org/pypi/{package}/json"


def _version_asked_for(released: list[str], requested: str) -> str:
    """The released version a pin names: that version itself, else the first release under
    it (`1.2` names `1.2.3`, never `1.21`); `""` when the registry has neither. `released`
    is newest first."""
    if requested in released:
        return requested
    return next((v for v in released if v.startswith(requested + ".")), "")


def _current_conda_subdir() -> str:
    """Return the conda subdir for this machine (osx-arm64, osx-64, linux-64, linux-aarch64)."""
    sysname = platform.system().lower()
    arch    = platform.machine().lower()
    if sysname == "darwin":
        return "osx-arm64" if arch in ("arm64", "aarch64") else "osx-64"
    if sysname == "linux":
        if arch in ("aarch64", "arm64"):
            return "linux-aarch64"
        return "linux-64"
    if sysname == "windows":
        return "win-64"
    return f"{sysname}-{arch}"


class PackageSearch:
    def __init__(self, config: dict):
        self.config = config

    def search(self, package_name: str, requested_version: str = "latest") -> dict[str, Any]:
        """
        Return install info for package_name.

        Result keys:
          found (bool), package_name, resolved_name, channel, version,
          conda_spec, install_command, description, input_types, output_types,
          check_command, notes

        A version is matched exactly or by its leading components (`1.2` names `1.2.3`,
        never `1.21`). An answer that found nothing says which case it is: the package is
        there at other versions (`package_search.version_not_found`, with `other_versions`),
        a registry did not answer (`package_search.registry_unreachable`, with
        `unreachable`), or no registry has the name (`package_search.not_found`). A find
        carries `other_versions` and `unreachable` too, when a registry asked before the
        one that answered said so.
        """
        canonical = package_name.strip()
        other_versions: list[dict] = []   # registries that have the package, not that version
        unreachable: list[dict] = []      # registries that did not answer

        def answered(registry: str, result: dict) -> dict:
            if result.get("released"):
                other_versions.append({"registry": registry, "versions": result["released"]})
            if result.get("outcome") == "broke":
                unreachable.append({"registry": registry, "error": str(result.get("error") or "")})
            return result

        def found(result: dict) -> dict:
            # what the registries asked before this one said: other versions there, or no answer
            said = (("other_versions", other_versions), ("unreachable", unreachable))
            return {**result, **{key: value for key, value in said if value}}

        # Try conda channels
        for channel in CHANNEL_PRIORITY:
            result = answered(channel, self._query_anaconda_api(canonical, channel, requested_version))
            if result["found"]:
                return found(result)

        # Try conda search subprocess as fallback
        result = self._conda_search(canonical, requested_version)
        if result["found"]:
            return found(result)

        # Try PyPI
        result = answered("pypi", self._query_pypi(canonical, requested_version))
        if result["found"]:
            return found(result)

        asked_for = f"'{canonical}'" + (f" at version {requested_version}" if requested_version != "latest" else "")
        if unreachable:
            return broke(
                "package_search.registry_unreachable", found=False, package_name=canonical,
                requested_version=requested_version, unreachable=unreachable, other_versions=other_versions,
                error=(f"{', '.join(u['registry'] for u in unreachable)} did not answer "
                       f"({unreachable[0]['error'][:200]}), and no registry that did has {asked_for}. "
                       "This says nothing about whether the package exists: ask again."))
        if other_versions:
            return refused(
                "package_search.version_not_found", found=False, package_name=canonical,
                requested_version=requested_version, other_versions=other_versions,
                error=(f"'{canonical}' has no version {requested_version}; "
                       + "; ".join(f"{o['registry']} has {', '.join(o['versions'][:5])}" for o in other_versions)
                       + ". Ask for one of those, or for the latest."))
        return refused(
            "package_search.not_found",
            found=False,
            package_name=canonical,
            error=(
                f"Could not find '{canonical}' in bioconda, conda-forge, or PyPI. "
                "Try an alternate spelling or check the tool's documentation for install instructions."
            ),
        )

    # -----------------------------------------------------------------------
    # Anaconda.org REST API
    # -----------------------------------------------------------------------

    def _query_anaconda_api(
        self, package_name: str, channel: str, requested_version: str
    ) -> dict:
        url = ANACONDA_API.format(channel=channel, package=package_name.lower())
        try:
            resp = requests.get(url, timeout=10)
        except requests.RequestException as e:
            return broke("package_search.anaconda_api_error", found=False, error=str(e))

        if resp.status_code == 404:
            return {"found": False}
        if resp.status_code != 200:
            return broke("package_search.anaconda_http_error", found=False,
                         error=f"anaconda API answered HTTP {resp.status_code} for {channel}/{package_name}")

        try:
            data = resp.json()
        except ValueError as e:
            # 200 but not JSON (rate-limit / proxy / captive-portal page) — a
            # flaky registry must not crash an autonomous search (C4).
            return broke("package_search.anaconda_bad_json", found=False,
                         error=f"anaconda API returned non-JSON: {e}")
        versions = sorted(
            data.get("versions", []),
            key=lambda v: self._version_sort_key(v),
            reverse=True,
        )
        if not versions:
            return {"found": False}

        if requested_version == "latest":
            version = versions[0]
        else:
            version = _version_asked_for(versions, requested_version)
            if not version:
                return {"found": False, "released": versions[:10]}

        # Platform filter — bioconda recipes are commonly osx-64 / linux-64 only;
        # surfacing this protects against the "found: true but conda install fails
        # with PackagesNotFoundError" trap on osx-arm64.
        available_subdirs = sorted({
            f.get("attrs", {}).get("subdir", "")
            for f in data.get("files", [])
            if f.get("version") == version and f.get("attrs", {}).get("subdir")
        })
        current_subdir = _current_conda_subdir()
        installable_here = (
            current_subdir in available_subdirs or "noarch" in available_subdirs
        )

        conda_spec = f"{package_name}={version}"
        install_cmd = f"conda install -c {channel} {conda_spec}"

        result = {
            "found": True,
            "package_name": package_name,
            "resolved_name": data.get("name", package_name),
            "channel": channel,
            "version": version,
            "all_versions": versions[:10],
            "available_subdirs": available_subdirs,
            "current_subdir": current_subdir,
            "installable_on_current_platform": installable_here,
            "conda_spec": conda_spec,
            "install_command": install_cmd,
            "description": data.get("summary", ""),
            "home": data.get("home", ""),
            "license": data.get("license", ""),
            "input_types": self._infer_input_types(data.get("summary", ""), package_name),
            "output_types": self._infer_output_types(data.get("summary", ""), package_name),
            "check_command": self._infer_check_command(package_name),
            "install_via": "conda",
            "notes": "",
        }
        if not installable_here and available_subdirs:
            result["warning"] = (
                f"Recipe exists in {channel} but has no build for {current_subdir} — "
                f"only {available_subdirs}. `conda install` will fail with PackagesNotFoundError."
            )
        return result

    # -----------------------------------------------------------------------
    # conda search subprocess fallback
    # -----------------------------------------------------------------------

    def _conda_search(self, package_name: str, requested_version: str) -> dict:
        version_suffix = f"={requested_version}" if requested_version != "latest" else ""
        argv = ["conda", "search"]
        for c in CHANNEL_PRIORITY:
            argv += ["-c", c]
        argv += [f"{package_name}{version_suffix}", "--json"]

        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
            data = json.loads(proc.stdout)
        except Exception:
            return {"found": False}

        if not data or package_name.lower() not in {k.lower() for k in data}:
            return {"found": False}

        key = next(k for k in data if k.lower() == package_name.lower())
        entries = sorted(data[key], key=lambda e: e.get("version", ""), reverse=True)
        if not entries:
            return {"found": False}

        best = entries[0]
        version = best.get("version", "unknown")
        channel = best.get("channel", "conda-forge").split("/")[-1]

        return {
            "found": True,
            "package_name": package_name,
            "resolved_name": key,
            "channel": channel,
            "version": version,
            "conda_spec": f"{package_name}={version}",
            "install_command": f"conda install -c {channel} {package_name}={version}",
            "description": "",
            "input_types": self._infer_input_types("", package_name),
            "output_types": self._infer_output_types("", package_name),
            "check_command": self._infer_check_command(package_name),
            "install_via": "conda",
            "notes": "Found via conda search fallback",
        }

    # -----------------------------------------------------------------------
    # PyPI fallback
    # -----------------------------------------------------------------------

    def _query_pypi(self, package_name: str, requested_version: str) -> dict:
        url = PYPI_API.format(package=package_name.lower())
        try:
            resp = requests.get(url, timeout=10)
        except requests.RequestException as e:
            return broke("package_search.pypi_error", found=False, error=str(e))

        if resp.status_code == 404:
            return {"found": False}
        if resp.status_code != 200:
            return broke("package_search.pypi_http_error", found=False,
                         error=f"PyPI answered HTTP {resp.status_code} for {package_name}")

        try:
            data = resp.json()
        except ValueError as e:
            # 200 but not JSON (a rate-limit or proxy page): no answer, and no crash (C4).
            return broke("package_search.pypi_bad_json", found=False, error=f"PyPI returned non-JSON: {e}")
        info = data.get("info", {})

        if requested_version == "latest":
            version = info.get("version", "unknown")
        else:
            releases = sorted(data.get("releases", {}), key=self._version_sort_key, reverse=True)
            version = _version_asked_for(releases, requested_version)
            if not version:
                return {"found": False, "released": releases[:10]}

        return {
            "found": True,
            "package_name": package_name,
            "resolved_name": info.get("name", package_name),
            "channel": "pypi",
            "version": version,
            "conda_spec": None,
            "install_command": f"pip install {package_name}=={version}",
            "description": info.get("summary", ""),
            "home": info.get("home_page", ""),
            "license": info.get("license", ""),
            "input_types": self._infer_input_types(info.get("summary", ""), package_name),
            "output_types": self._infer_output_types(info.get("summary", ""), package_name),
            "check_command": self._infer_check_command(package_name),
            "install_via": "pip",
            "notes": "Not found in conda — using pip. Consider wrapping in conda env.",
        }

    # -----------------------------------------------------------------------
    # Heuristics for input/output types and check commands
    # (Claude uses these as hints; it will reason further from the description)
    # -----------------------------------------------------------------------

    _INPUT_HINTS = {
        "fastq": ["bwa", "star", "hisat2", "bowtie", "minimap2", "salmon", "kallisto",
                  "trim_galore", "trimmomatic", "fastp", "cutadapt", "fastqc"],
        "bam_sam": ["samtools", "picard", "gatk", "featurecounts", "htseq", "deeptools",
                    "macs2", "macs3", "homer", "bamtools", "subread"],
        "vcf": ["bcftools", "vep", "snpeff", "annovar", "plink", "beagle", "shapeit"],
        "fasta": ["spades", "velvet", "prokka", "augustus", "repeatmasker", "blast",
                  "diamond", "makeblastdb", "bwa", "minimap2"],
        "bed": ["bedtools", "homer", "macs2", "deeptools", "ucsc"],
        "counts_matrix": ["deseq2", "edger", "limma", "seurat"],
    }

    _OUTPUT_HINTS = {
        "bam": ["bwa", "star", "hisat2", "bowtie", "minimap2", "samtools sort"],
        "vcf": ["gatk", "bcftools", "deepvariant", "strelka", "mutect2", "freebayes", "clair3", "medaka"],
        "counts_matrix": ["featurecounts", "htseq", "salmon", "kallisto", "stringtie"],
        "bed": ["macs2", "macs3", "homer", "bedtools"],
        "fasta": ["spades", "velvet", "trinity", "flye"],
        "bigwig": ["deeptools", "bamcoverage", "bamcompare"],
    }

    _CHECK_COMMANDS = {
        "bwa": "bwa 2>&1 | head -3",
        "star": "STAR --version",
        "hisat2": "hisat2 --version | head -1",
        "samtools": "samtools --version | head -1",
        "gatk": "gatk --version",
        "bcftools": "bcftools --version | head -1",
        "minimap2": "minimap2 --version",
        "salmon": "salmon --version",
        "kallisto": "kallisto version",
        "featurecounts": "featureCounts -v 2>&1 | head -2",
        "deeptools": "deeptools --version",
        "macs2": "macs2 --version",
        "macs3": "macs3 --version",
        "spades": "spades.py --version",
        "fastp": "fastp --version 2>&1 | head -1",
        "trimmomatic": "trimmomatic -version",
        "fastqc": "fastqc --version",
        "picard": "picard --version 2>&1 | head -1",
    }

    def _infer_input_types(self, description: str, package_name: str) -> list[str]:
        name_lower = package_name.lower()
        found = []
        for itype, tools in self._INPUT_HINTS.items():
            if any(t in name_lower for t in tools):
                found.append(itype)
        return found or ["unknown"]

    def _infer_output_types(self, description: str, package_name: str) -> list[str]:
        name_lower = package_name.lower()
        found = []
        for otype, tools in self._OUTPUT_HINTS.items():
            if any(t in name_lower for t in tools):
                found.append(otype)
        return found or ["unknown"]

    def _infer_check_command(self, package_name: str) -> str:
        return self._CHECK_COMMANDS.get(
            package_name.lower(), f"{package_name.lower()} --version 2>&1 | head -3"
        )

    @staticmethod
    def _version_sort_key(version_str: str):
        """PEP 440-aware version key. Uses packaging.version.Version when
        available so '0.7.17' sorts above '0.7.3a' (the naive tuple-and-string
        approach gets this backwards because (1, '3a') > (0, 17))."""
        try:
            from packaging.version import InvalidVersion, Version
            try:
                return (1, Version(version_str))
            except InvalidVersion:
                return (0, Version("0"))   # unparseable → sorted to the bottom
        except ImportError:
            # Fallback: simple tuple comparison. Imperfect for versions with
            # letter suffixes but better than nothing.
            parts: list = []
            for part in version_str.replace("-", ".").split("."):
                try:
                    parts.append((0, int(part)))
                except ValueError:
                    parts.append((1, part))
            return (0, parts)
