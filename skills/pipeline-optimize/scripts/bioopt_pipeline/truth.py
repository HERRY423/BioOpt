"""Freeze local GIAB assets and compare gathered single-sample callsets in their own regions."""

import json
import math
import re
from pathlib import Path

from bioopt.variant_benchmark import NoEvaluableVariants, benchmark, sample_name

from .files import checksum, dump, file_stamp, new_directory
from .intervals import bed_rows, canonical_bed, intersect, reference_order, write_bed
from .vcf import index_path, validate_reference

RELEASE = "https://ftp.ncbi.nlm.nih.gov/ReferenceSamples/giab/release/AshkenazimTrio/HG002_NA24385_son/v5.0q/"
ENGINES = {
    "small": {
        "engine": "hap.py",
        "container": "jmcdani20/hap.py@sha256:0812d37e7210011e407914deb3da2094ec8258077b21d3211e694e5ca303b489",
        "executable": "/opt/hap.py/bin/hap.py",
        "version": None,
    },
    "sv": {
        "engine": "truvari",
        "container": "quay.io/biocontainers/truvari@sha256:022be7a2dfe5decf1aff8d007a914f56ed68d0bc224888e1764820922bc11935",
        "version": "5.3.0",
    },
}


def digest_lists(paths):
    entries = {}
    for path in paths:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            gnu = re.fullmatch(r"([\da-fA-F]{32}|[\da-fA-F]{64})\s+\*?(.+)", line)
            bsd = re.fullmatch(r"(?:MD5|SHA256) \((.+)\) = ([\da-fA-F]{32}|[\da-fA-F]{64})", line)
            if gnu:
                digest, name = gnu.groups()
            elif bsd:
                name, digest = bsd.groups()
            else:
                raise ValueError(f"{path}: expected md5sum or sha256sum format")
            key = Path(name).name, "md5" if len(digest) == 32 else "sha256"
            if key in entries and entries[key] != digest.lower():
                raise ValueError(f"conflicting checksum entries for {name}")
            entries[key] = digest.lower()
    return entries


def file_info(path):
    if not path.is_file() or not path.stat().st_size:
        raise ValueError(f"missing or empty input: {path}")
    before = file_stamp(path)
    digest = checksum(path)
    if file_stamp(path) != before:
        raise ValueError(f"file changed during fingerprinting: {path}")
    return {"path": str(path.absolute()), "sha256": digest}


def check_published(path, info, entries, required):
    matches = [(algo, digest) for (name, algo), digest in entries.items() if name == path.name]
    if required and not matches:
        raise ValueError(f"missing publisher checksum for {path.name}")
    for algo, digest in matches:
        if (info["sha256"] if algo == "sha256" else checksum(path, algo)) != digest:
            raise ValueError(f"publisher {algo} mismatch: {path}")
    if matches:
        info["supplied_checksums"] = dict(matches)


def named_strata(specs):
    result = {}
    for spec in specs:
        name, sep, filename = spec.partition("=")
        if (
            not sep
            or not filename
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", name)
            or name in result
            or name == "overall"
        ):
            raise ValueError(f"expected a unique NAME=BED: {spec}")
        result[name] = Path(filename)
    return result


def lock(args):
    q100 = args.preset == "q100-grch38"
    sample = args.sample or ("HG002" if q100 else None)
    if not sample or q100 and sample != "HG002":
        raise ValueError("use HG002 for q100-grch38 or provide --sample for a custom bundle")
    if q100 and not args.checksums:
        raise ValueError(
            "q100-grch38 requires publisher checksum lists for both VCF/BED pairs and the reference"
        )
    entries = digest_lists(args.checksums)
    strata = named_strata(args.stratum)
    required = {}
    for item in args.require_class:
        scope, sep, variant = item.partition("=")
        if not sep or scope not in {"overall", *strata} or variant not in {"SNP", "INDEL", "SV"}:
            raise ValueError(f"invalid required variant class or scope: {item}")
        classes = required.setdefault(scope, [])
        if variant in classes:
            raise ValueError(f"duplicate required variant class: {item}")
        classes.append(variant)
    if args.max_engine_delta is not None and not 0 <= args.max_engine_delta <= 1:
        raise ValueError("--max-engine-delta must be between zero and one")
    ref = args.reference
    fai = Path(str(ref) + ".fai")
    order = reference_order(fai)
    if q100 and any(
        order.get(c, (0, 0))[1] != n
        for c, n in (("chr1", 248956422), ("chrX", 156040895), ("chrY", 57227415))
    ):
        raise ValueError("q100-grch38 requires the GRCh38 reference, including chr1, chrX and chrY")
    paths = {"reference": ref, "fai": fai}
    if ref.suffix.lower() in (".gz", ".bgz", ".bgzf"):
        paths["gzi"] = Path(str(ref) + ".gzi")
    if args.small_truth.samefile(args.sv_truth) or args.small_bed.samefile(args.sv_bed):
        raise ValueError("provide separate small-variant and SV truth VCF/BED pairs")
    if q100:
        # Official releases distinguish small and structural variant artifacts in their filenames.
        for kind, token in (("small", "smvar"), ("sv", "stvar")):
            for field in ("truth", "bed"):
                filename = getattr(args, f"{kind}_{field}").name.lower()
                if not filename.startswith("hg002_grch38_v5.0q_") or token not in filename:
                    raise ValueError(f"expected the published {token} filename for {kind} {field}")
    data = {
        "schema": 1,
        "preset": args.preset,
        "sample": sample,
        "engines": ENGINES,
        "source": {
            "benchmark": "GIAB HG002 v5.0q",
            "assembly": "T2T-HG002 Q100 v1.1",
            "reference": "GRCh38",
            "release": RELEASE,
        }
        if q100
        else {"benchmark": "user supplied"},
        "thresholds": {},
        "required_classes": required,
        "max_engine_delta": args.max_engine_delta,
        "truth_samples": {},
        "regions": {},
        "strata": list(strata),
        "checksum_lists": [file_info(p) for p in args.checksums],
    }
    originals = [
        *paths.values(),
        args.small_truth,
        args.sv_truth,
        args.small_bed,
        args.sv_bed,
        *strata.values(),
        *args.checksums,
    ]
    initial_stamps = {p: file_stamp(p) for p in originals}
    with new_directory(args.out) as stage:
        analysis_beds = {}
        for i, (name, p) in enumerate(strata.items()):
            paths["stratum_" + name] = p
            local = stage / f"stratum-{i}.bed"
            canonical_bed(p, local, order)
            analysis_beds[name] = local
        for kind in ENGINES:
            truth = getattr(args, kind + "_truth")
            bed = getattr(args, kind + "_bed")
            limits = {m: getattr(args, f"{kind}_min_{m}") for m in ("precision", "recall")}
            if not all(math.isfinite(v) and 0 <= v <= 1 for v in limits.values()):
                raise ValueError("precision and recall must lie in [0, 1]")
            truth_sample = getattr(args, kind + "_truth_sample") or sample
            if sample_name(truth) != truth_sample:
                raise ValueError(f"{kind} truth sample differs from the declared header name {truth_sample}")
            validate_reference(truth, order)
            data["truth_samples"][kind] = truth_sample
            data["thresholds"][kind] = limits
            paths.update({kind + "_truth": truth, kind + "_index": index_path(truth), kind + "_bed": bed})
            mask = stage / (kind + ".bed")
            coverage = canonical_bed(bed, mask, order)
            if not coverage["bases"]:
                raise ValueError(f"empty {kind} confident mask")
            scopes = {"overall": {"file": mask.name, "sha256": checksum(mask), **coverage}}
            for i, (name, stratum) in enumerate(analysis_beds.items()):
                target = stage / f"{kind}-stratum-{i}.bed"
                with target.open("w", newline="\n", encoding="utf-8") as f:
                    info = write_bed(
                        f, intersect(bed_rows(mask, order), bed_rows(stratum, order)), list(order)
                    )
                if not info["bases"]:
                    raise ValueError(f"no {kind} confident bases in requested stratum {name}")
                scopes[name] = {"file": target.name, "sha256": checksum(target), **info}
            data["regions"][kind] = scopes
            for ext in (".tbi", ".csi"):
                extra = Path(str(truth) + ext)
                if extra.is_file() and extra != paths[kind + "_index"]:
                    paths[kind + "_alternate_index"] = extra
        for path in analysis_beds.values():
            path.unlink()
        data["files"] = {role: file_info(path) for role, path in paths.items()}
        required = {"small_truth", "small_bed", "sv_truth", "sv_bed", "reference"}
        for role, path in paths.items():
            check_published(path, data["files"][role], entries, q100 and role in required)
        if any(file_stamp(p) != stamp for p, stamp in initial_stamps.items()):
            raise ValueError("truth inputs changed during locking")
        dump(stage / "manifest.json", data)
        digest = checksum(stage / "manifest.json")
        (stage / "manifest.sha256").write_text(digest + "\n", encoding="ascii")
    return {"preset": args.preset, "manifest_sha256": digest, "regions": data["regions"]}


def open_lock(bundle, expected):
    manifest = bundle / "manifest.json"
    digest = checksum(manifest)
    if digest != (bundle / "manifest.sha256").read_text().strip() or expected and digest != expected:
        raise ValueError("truth manifest digest mismatch")
    data = json.loads(manifest.read_bytes())
    if data.get("schema") != 1 or data.get("engines") != ENGINES:
        raise ValueError("unsupported truth manifest or evaluator configuration")
    for item in [*data["files"].values(), *data["checksum_lists"]]:
        if checksum(Path(item["path"])) != item["sha256"]:
            raise ValueError(f"locked file changed: {item['path']}")
    for kind in ENGINES:
        vcf = Path(data["files"][kind + "_truth"]["path"])
        actual = {str(Path(str(vcf) + ext)) for ext in (".tbi", ".csi") if Path(str(vcf) + ext).is_file()}
        locked = {
            item["path"]
            for role, item in data["files"].items()
            if role in (kind + "_index", kind + "_alternate_index")
        }
        if actual != locked:
            raise ValueError(f"locked {kind} VCF index set changed")
    for scopes in data["regions"].values():
        for item in scopes.values():
            if checksum(bundle / item["file"]) != item["sha256"]:
                raise ValueError(f"locked confident mask changed: {item['file']}")
    return data, digest


def scoped_benchmark(truth, query, ref, mask, **options):
    try:
        return benchmark(truth, query, ref, mask, **options)
    except NoEvaluableVariants:
        return {
            "status": "not_evaluable",
            "engine": options["engine"],
            "classes": {},
            "strata": {k: {"status": "not_evaluable", "classes": {}} for k in options.get("strata", {})},
        }


def require_support(report, required, classes):
    for scope, subset in (("overall", report), *report["strata"].items()):
        missing = []
        for variant in sorted(set(required.get(scope, ())) & classes):
            counts = subset["classes"].get(variant, {})
            if not (counts.get("truth_tp", 0) + counts.get("fn", 0) and counts.get("query_tp", 0) + counts.get("fp", 0)):
                missing.append(variant)
        if missing:
            subset.update(status="different", missing_required_classes=missing)
            report["status"] = "different"


def engine_agreement(primary, secondary, limit):
    checks = {}
    passed = primary["status"] == secondary["status"] == "pass"
    for scope in ("overall", *primary["strata"]):
        a, b = [r if scope == "overall" else r["strata"][scope] for r in (primary, secondary)]
        checks[scope] = {}
        passed = passed and a["status"] == b["status"] == "pass"
        for variant in sorted(a["classes"].keys() | b["classes"].keys()):
            deltas = None
            if variant in a["classes"] and variant in b["classes"]:
                deltas = {key: abs(a["classes"][variant][key] - b["classes"][variant][key])
                          for key in ("precision", "recall")}
            checks[scope][variant] = deltas
            if deltas is None or max(deltas.values()) > limit:
                passed = False
    return {"status": "pass" if passed else "different", "max_delta": limit,
            "absolute_differences": checks, "xcmp": secondary}


def evaluate(bundle, small_query, sv_query, out, expected=None):
    query_paths = [small_query, sv_query]
    for p in (small_query, sv_query):
        query_paths.extend(Path(str(p) + ext) for ext in (".tbi", ".csi") if Path(str(p) + ext).is_file())
    query_stamps = {p: file_stamp(p) for p in query_paths}
    data, digest = open_lock(bundle, expected)
    ref = Path(data["files"]["reference"]["path"])
    order = reference_order(Path(data["files"]["fai"]["path"]))
    result = {
        "status": "pass",
        "source": data["source"],
        "sample": data["sample"],
        "manifest_sha256": digest,
        "queries": {},
        "evaluations": {},
    }
    with new_directory(out) as stage:
        for kind, query in (("small", small_query), ("sv", sv_query)):
            if sample_name(query) != data["sample"]:
                raise ValueError(f"{kind} candidate sample differs from {data['sample']}")
            validate_reference(query, order)
            result["queries"][kind] = {"vcf": file_info(query), "index": file_info(index_path(query))}
            alternate = [
                p
                for p in query_paths
                if p != index_path(query) and str(p) in (str(query) + ".csi", str(query) + ".tbi")
            ]
            if alternate:
                result["queries"][kind]["alternate_index"] = file_info(alternate[0])
            truth = Path(data["files"][kind + "_truth"]["path"])
            scopes = data["regions"][kind]
            overall = bundle / scopes["overall"]["file"]
            limits = data["thresholds"][kind]
            options = dict(
                **ENGINES[kind],
                min_precision=limits["precision"],
                min_recall=limits["recall"],
                query_sample=data["sample"],
            )
            if kind == "small":
                # Internal labels avoid collisions with hap.py's built-in subsets.
                scope_ids = {f"BIOOPT_S{i}": name for i, name in enumerate(data["strata"])}
                def small_report(engine):
                    report = scoped_benchmark(
                        truth, query, ref, overall, **options, hap_engine=engine,
                        strata={key: bundle / scopes[name]["file"] for key, name in scope_ids.items()},
                        gender="male" if data["preset"] == "q100-grch38" else None,
                    )
                    report["strata"] = {scope_ids[k]: v for k, v in report["strata"].items()}
                    require_support(report, data.get("required_classes", {}), {"SNP", "INDEL"})
                    return report

                report = small_report("vcfeval")
                if data.get("max_engine_delta") is not None:
                    agreement = engine_agreement(report, small_report("xcmp"), data["max_engine_delta"])
                    report["engine_agreement"] = agreement
                    if agreement["status"] != "pass":
                        report["status"] = "different"
            else:
                report = scoped_benchmark(truth, query, ref, overall, **options)
                report["strata"] = {}
                for name in data["strata"]:
                    part = scoped_benchmark(truth, query, ref, bundle / scopes[name]["file"], **options)
                    report["strata"][name] = {"status": part["status"], "classes": part["classes"]}
                require_support(report, data.get("required_classes", {}), {"SV"})
            result["evaluations"][kind] = report
            if report["status"] != "pass" or any(s["status"] != "pass" for s in report["strata"].values()):
                result["status"] = "different"
        if any(file_stamp(p) != stamp for p, stamp in query_stamps.items()):
            raise ValueError("candidate inputs changed during evaluation")
        dump(stage / "evaluation.json", result)
    return result
