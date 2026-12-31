"""Description → record: a pipeline as its author writes it, checked, and the record
built from it.

`pipeline_description.parse` reads the description's shape and refuses every field
that does not fit in ONE refusal; `check` answers every mistake in a description that
parses, each naming where it is; `build_record` turns a description that passes into
the `PipelineRecord` the Nextflow generator, the page and the proof read. A stage
`align` is the record's stage `ALIGN`; a placeholder is the upper case of the name it
names (`{gtf}` → `{GTF}`); an earlier stage's output is bound to its file's name; and
the record says nothing the description does not. Pinned on the fixtures' descriptions
(`rnaseq_description`, `de_description`, `probe_description`).
"""
from __future__ import annotations

import hashlib

import pytest
from pipeline_fixtures import (DESEQ2_TEXT, DIGEST, ENV_NAME, ENVS, GTF, INDEX, MERGE_TEXT, REQUEST_KEY, RUN,
                               RUN_THREADS, SAMPLES, de_description, de_record, probe_description, problems_of,
                               record_of, rnaseq_description, rnaseq_record)

from agent.skills import pipeline_description as pd
from agent.skills import pipeline_record as pr
from agent.skills.pipeline_render_nextflow import render_nextflow

#: What every refused name is told.
_NAME_RULE = "names are lower case, start with a letter and use only letters, digits and `_`"
#: What a name the system already uses is told.
_TAKEN = ("that name is taken (a built-in placeholder, a param every pipeline has, or a word the generated "
          "Nextflow reserves); pick another")
#: What a file's path is held to, the launch's own rule.
_PATH_RULE = "is not an absolute path of letters, digits and `._/+-`"


def _refusal(description) -> pr.PipelineRefusal:
    """The refusal `parse` raises for a description whose shape does not fit."""
    with pytest.raises(pr.PipelineRefusal) as e:
        pd.parse(description)
    return e.value


# ── parse: the shape ──────────────────────────────────────────────────────────


class TestParse:
    def test_unknown_keys_anywhere_are_refused_in_one_refusal_naming_every_field(self):
        desc = rnaseq_description()
        desc["extra"] = 1
        desc["stages"]["hisat2"]["cmd"] = "hisat2"
        desc["params"]["gtf"]["path"] = GTF
        desc["samples"]["columns"]["reads"]["type"] = "file"
        e = _refusal(desc)
        assert e.code == "pipeline.description_invalid"
        for problem in ("extra: Extra inputs are not permitted",
                        "stages.hisat2.cmd: Extra inputs are not permitted",
                        "params.gtf.path: Extra inputs are not permitted",
                        "samples.columns.reads.type: Extra inputs are not permitted"):
            assert problem in e.problems, e.problems
        assert e.error.startswith(f"the description has {len(e.problems)} problem(s): ")
        assert all(p in e.error for p in e.problems)
        assert e.remedy.startswith("fix each and build again; the shape is: name: <lower_case_name> · ")

    def test_an_unknown_key_in_a_script_given_as_text_is_refused(self):
        desc = de_description()
        desc["params"]["merge_script"]["script"]["mode"] = "755"
        assert "params.merge_script.script.mode: Extra inputs are not permitted" in _refusal(desc).problems

    def test_a_description_that_is_not_a_mapping_is_refused_with_the_shape(self):
        e = _refusal(["name", "stages"])
        assert e.code == "pipeline.description_invalid"
        assert e.error == "the description must be a mapping with name, samples, stages and results, got list"
        assert e.remedy == "the shape is: " + " · ".join(pd.SHAPE)

    def test_a_missing_field_and_a_misspelt_scope_are_refused(self):
        desc = rnaseq_description()
        del desc["results"]
        desc["stages"]["samtools"]["per"] = "cohrt"
        assert _refusal(desc).problems == ["stages.samtools.per: Input should be 'sample' or 'cohort'",
                                           "results: Field required"]


# ── check: every mistake, at once ─────────────────────────────────────────────


class TestCheck:
    def test_every_problem_is_answered_at_once(self):
        """Six unrelated mistakes, six problems: `check` does not stop at the first, and
        `build_record` refuses with the same list."""
        desc = rnaseq_description()
        desc["name"] = "RNAseq"
        desc["stages"]["htseq_count"]["run"] = RUN["htseq_count"].replace("{gtf}", "{gff}")
        desc["stages"]["hisat2"]["cpus"] = 0
        desc["samples"]["rows"][1]["reads"] = "reads/SRR1039509.fastq.gz"
        desc["results"] = ["hisat2.bam", "htseq_count.table"]
        problems = problems_of(desc)
        assert problems == [
            "name 'RNAseq': lower case, starting with a letter, letters digits and `_`, at most 64 characters "
            "(it names the directory and the cluster job)",
            f"samples.rows[2].reads: 'reads/SRR1039509.fastq.gz' {_PATH_RULE}",
            "stage hisat2: cpus must be 1 or more",
            "stage htseq_count: {gff} is not a column, a param or a built-in (sample, cpus, samplesheet); "
            "declare it or fix the name",
            "results: 'htseq_count.table' is not an output; the outputs are "
            "['hisat2.bam', 'htseq_count.counts', 'samtools.bai']",
            "param gtf: no stage uses {gtf}",
        ]
        with pytest.raises(pr.PipelineRefusal) as e:
            record_of(desc)
        assert e.value.code == "pipeline.description_invalid" and e.value.problems == problems
        assert e.value.error.startswith("the description has 6 problem(s): name 'RNAseq': ")

    def test_the_fixture_descriptions_have_no_problem(self):
        assert problems_of(rnaseq_description()) == []
        assert problems_of(rnaseq_description(threads=True)) == []
        assert problems_of(de_description()) == []
        assert problems_of(de_description(scripts_by_path=True)) == []


class TestNames:
    def test_names_are_lower_case_words(self):
        problems = problems_of(probe_description(
            {"Align": {"run": "cat {r1} {r_2} {2ref} > a.txt", "out": {"Txt": "a.txt"}}},
            columns={"r-1": "file", "r1": "file"}, rows=[{"sample": "s1", "r-1": "/a", "r1": "/b"}],
            params={"2ref": {"value": "x"}}))
        for problem in (f"column 'r-1': {_NAME_RULE}", f"param '2ref': {_NAME_RULE}", f"stage 'Align': {_NAME_RULE}",
                        f"stage Align output 'Txt': {_NAME_RULE}"):
            assert problem in problems, problems
        name = "x" * 65
        assert problems_of(rnaseq_description(name=name)) == [
            f"name {name!r}: lower case, starting with a letter, letters digits and `_`, at most 64 characters "
            f"(it names the directory and the cluster job)"]

    def test_a_built_in_or_reserved_name_is_refused(self):
        problems = problems_of(probe_description(
            {"workflow": {"run": "x {sample} {outdir} > o.txt", "out": {"txt": "o.txt"}}},
            columns={"outdir": "value", "sample": "value"}, params={"cpus": {"value": "4"}},
            rows=[{"sample": "s1", "outdir": "o"}]))
        for problem in (f"column 'outdir': {_TAKEN}", f"column 'sample': {_TAKEN}", f"param 'cpus': {_TAKEN}",
                        f"stage 'workflow': {_TAKEN}"):
            assert problem in problems, problems

    def test_a_column_or_a_param_named_cpus_is_refused(self):
        """`{cpus}` is the stage's CPU request; a column or a param cannot take its name."""
        desc = rnaseq_description(threads=True)
        desc["samples"]["columns"]["cpus"] = "value"
        for row in desc["samples"]["rows"]:
            row["cpus"] = "4"
        desc["params"]["cpus"] = {"value": "4"}
        problems = problems_of(desc)
        assert f"column 'cpus': {_TAKEN}" in problems and f"param 'cpus': {_TAKEN}" in problems, problems

    def test_a_column_a_param_and_a_stage_cannot_share_a_name(self):
        problems = problems_of(probe_description(
            {"gtf": {"run": "x {gtf} {reads} > o.txt", "out": {"txt": "o.txt"}}},
            columns={"reads": "file", "gtf": "file"}, rows=[{"sample": "s1", "reads": "/r", "gtf": "/g"}],
            params={"reads": {"file": "/x"}, "gtf": {"file": "/y"}}))
        assert problems == ["param reads: a column has that name; one placeholder is one thing",
                            "param gtf: a column has that name; one placeholder is one thing",
                            "stage gtf: a column or param has that name; name them apart"]


class TestPlaceholders:
    def test_a_placeholder_nothing_declares_is_named(self):
        desc = rnaseq_description()
        desc["stages"]["hisat2"]["run"] = RUN["hisat2"].replace("{reads}", "{reads} {nope}")
        assert problems_of(desc) == [
            "stage hisat2: {nope} is not a column, a param or a built-in (sample, cpus, samplesheet); "
            "declare it or fix the name"]

    def test_a_placeholder_in_upper_case_or_malformed_is_not_a_placeholder(self):
        desc = rnaseq_description()
        desc["stages"]["hisat2"]["run"] = RUN["hisat2"].replace("{reads}", "{reads} {R1} {hisat2.bam.bai}")
        assert problems_of(desc) == [
            "stage hisat2: {R1} is not a placeholder; write `{name}` or `{stage.output}` in lower case",
            "stage hisat2: {hisat2.bam.bai} is not a placeholder; write `{name}` or `{stage.output}` in lower case"]


class TestStageReads:
    def test_a_stage_reads_only_earlier_stages_known_stages_and_their_outputs(self):
        desc = rnaseq_description()
        desc["stages"]["samtools"]["run"] = "samtools index {hisat2.bam} {htseq_count.counts} {star.bam}"
        assert problems_of(desc) == [
            "stage samtools: {htseq_count.counts} names stage htseq_count, which comes later (a stage reads only "
            "the stages before it)",
            "stage samtools: {star.bam} names no stage; the stages before it are ['hisat2']"]

    def test_a_read_of_a_stage_whose_name_is_refused_is_checked_like_any_other_read(self):
        """`import` is a word the generated Nextflow reserves. The name is the one problem:
        the stage after it reads an EARLIER stage, and is not told it reads a later one."""
        def described(read: str) -> dict:
            return probe_description({
                "import": {"run": "samtools import -0 {reads} -o {sample}.bam", "out": {"ubam": "{sample}.bam"}},
                "flagstat": {"run": f"samtools flagstat {read} > {{sample}}.txt", "out": {"stats": "{sample}.txt"}}},
                columns={"reads": "file"}, rows=[{"sample": "s1", "reads": "/r"}])
        assert problems_of(described("{import.ubam}")) == [f"stage 'import': {_TAKEN}"]
        assert problems_of(described("{import.bam}")) == [
            f"stage 'import': {_TAKEN}", "stage flagstat: stage import has no output 'bam'; it writes ['ubam']"]

    def test_a_stage_naming_its_own_output_is_told_to_write_the_file_by_name(self):
        desc = rnaseq_description()
        desc["stages"]["hisat2"]["run"] = RUN["hisat2"] + " && ls {hisat2.bam}"
        assert problems_of(desc) == [
            "stage hisat2: {hisat2.bam} is this stage's own output; its own command writes the file by name, "
            "and `{stage.output}` is how a later stage reads it"]

    def test_an_output_a_stage_does_not_write_is_refused_naming_what_it_writes(self):
        desc = rnaseq_description()
        desc["stages"]["samtools"]["run"] = "samtools index {hisat2.missing}"
        assert problems_of(desc) == ["stage samtools: stage hisat2 has no output 'missing'; it writes ['bam']"]

    def test_a_per_sample_stage_cannot_read_a_cohort_stages_output(self):
        desc = de_description()
        desc["stages"]["report"] = {"env": ENV_NAME, "run": "cp {deseq2.table} {sample}.de.tsv",
                                    "out": {"copy": "{sample}.de.tsv"}}
        assert problems_of(desc) == [
            "stage report: {deseq2.table} is written once for the cohort, and a per-sample stage cannot read it; "
            "pass a shared file as a param instead"]


class TestCohortStages:
    def test_a_cohort_stage_cannot_use_the_sample_or_a_column(self):
        desc = de_description()
        desc["stages"]["merge_counts"]["run"] = "Rscript {merge_script} {htseq_count.counts} {sample} {reads} m.tsv"
        desc["stages"]["merge_counts"]["out"] = {"matrix": "m.tsv"}
        desc["stages"]["deseq2"]["run"] = desc["stages"]["deseq2"]["run"].replace("{merge_counts.matrix}", "m.tsv")
        desc["stages"]["deseq2"]["out"]["table"] = "{sample}.deseq2_results.tsv"
        assert problems_of(desc) == [
            "stage merge_counts: {sample} is per sample, but a cohort stage runs once; it reads {samplesheet} or "
            "another stage's output",
            "stage merge_counts: {reads} is per sample, but a cohort stage runs once; it reads {samplesheet} or "
            "another stage's output",
            "stage deseq2 output table: a cohort stage writes once; {sample} has no value there"]

    def test_a_collected_output_is_named_after_the_sample_or_a_pattern(self):
        desc = de_description()
        desc["stages"]["merge_counts"]["run"] = "Rscript {merge_script} {htseq_count.counts} {hisat2.bam} m.tsv"
        desc["stages"]["merge_counts"]["out"] = {"matrix": "counts_matrix.tsv"}
        assert problems_of(desc) == [
            "stage merge_counts: {hisat2.bam} is 'aligned.bam' for every sample, so the collected copies would "
            "overwrite each other; put {sample} in that file's name in stage hisat2"]
        pattern = de_description()
        pattern["stages"]["htseq_count"]["out"]["counts"] = "*.counts.tsv"
        assert problems_of(pattern) == []

    def test_a_list_output_cannot_be_collected(self):
        desc = de_description()
        desc["stages"]["hisat2"]["run"] = ("hisat2 -p 4 -x {hisat2_index} -U {reads} | samtools sort -o {sample}.bam "
                                           "&& samtools index {sample}.bam")
        desc["stages"]["hisat2"]["out"]["bam"] = ["{sample}.bam", "{sample}.bam.bai"]
        desc["stages"]["merge_counts"]["run"] += " {hisat2.bam}"
        assert problems_of(desc) == [
            "stage merge_counts: {hisat2.bam} is 2 files per sample; a cohort stage collects ONE output per sample, "
            "so give the file it needs its own output name in stage hisat2"]


class TestOutputs:
    def test_an_output_file_name_is_bare(self):
        desc = rnaseq_description()
        desc["stages"]["hisat2"]["out"]["bam"] = "sub/aligned.bam"
        assert ("stage hisat2 output bam: 'sub/aligned.bam' must be a bare file name in the stage's working "
                "directory (letters, digits, `_.-`, `*` or `?` for a pattern, placeholders)") in problems_of(desc)

    def test_an_output_file_name_is_written_once_in_the_whole_description(self):
        desc = rnaseq_description()
        desc["stages"]["samtools"]["out"]["bai"] = "aligned.bam"
        assert problems_of(desc) == [
            "stage samtools output bai: 'aligned.bam' is also written by hisat2.bam; every output file has its "
            "own name"]

    def test_an_output_file_name_holds_only_the_sample_or_a_values_placeholder(self):
        desc = rnaseq_description()
        desc["stages"]["htseq_count"]["out"]["counts"] = "{gtf}.{hisat2.bam}.{R1}.counts.tsv"
        assert problems_of(desc) == [
            "stage htseq_count output counts: {R1} is not a placeholder; write `{sample}` or a value's name in "
            "lower case",
            "stage htseq_count output counts: a file name may hold {sample} or a value's placeholder, not {gtf}",
            "stage htseq_count output counts: a file name may hold {sample} or a value's placeholder, not "
            "{hisat2.bam}"]
        value = rnaseq_description()
        value["stages"]["htseq_count"]["out"]["counts"] = "{sample}.{stranded}.counts.tsv"
        assert problems_of(value) == []

    @pytest.mark.parametrize("name, value", [("{sample}.{tag}.counts.tsv", "sub/x"), ("{tag}", "..")])
    def test_a_value_in_a_file_name_is_checked_as_the_name_it_makes(self, name, value):
        """A value may hold a `/` in a command; in a file name it would write somewhere else."""
        desc = rnaseq_description()
        desc["params"]["tag"] = {"value": value}
        desc["stages"]["htseq_count"]["out"]["counts"] = name
        assert problems_of(desc) == [
            f"stage htseq_count output counts: {{tag}} is {value!r}, so {name!r} would not be a bare file name; "
            f"a value used in a file name holds no `/`"]

    def test_a_columns_value_in_a_file_name_is_checked_in_every_row(self):
        desc = de_description()
        desc["stages"]["htseq_count"]["out"]["counts"] = "{sample}.{donor}.counts.tsv"
        desc["samples"]["rows"][1]["donor"] = "N/A"
        assert ("stage htseq_count output counts: {donor} is 'N/A', so '{sample}.{donor}.counts.tsv' would not be "
                "a bare file name; a value used in a file name holds no `/`") in problems_of(desc)


class TestCommands:
    @pytest.mark.parametrize("run, problem", [
        ("samtools index {hisat2.bam}\nsamtools idxstats {hisat2.bam}",
         "run is ONE command line (join commands with `&&` or a pipe; longer logic belongs in a script passed as "
         "a param)"),
        ("samtools index {hisat2.bam}\rsamtools idxstats {hisat2.bam}", "run is ONE command line"),
        ("samtools index {hisat2.bam} $HOME", "run contains a `$`"),
        ("samtools index {hisat2.bam} \\", "run contains a backslash"),
        ('samtools index """ {hisat2.bam}', "run contains three double quotes"),
        ("   ", "run is empty"),
    ])
    def test_a_stage_runs_one_command_line_nextflow_carries_as_written(self, run, problem):
        desc = rnaseq_description()
        desc["stages"]["samtools"]["run"] = run
        problems = problems_of(desc)
        assert any(p.startswith(f"stage samtools: {problem}") for p in problems), problems
        if "contains" in problem:
            assert (f"stage samtools: {problem}, which Nextflow rewrites before the command runs; move that logic "
                    f"into a script and call it ({{script: …}} under params)") in problems

    def test_a_path_on_this_machine_written_into_a_command_is_refused_naming_it(self, tmp_path, monkeypatch):
        """A file the pipeline reads is declared and named by its placeholder: a path under
        this machine's workspace, test data, conda envs or the user's home, written into the
        command, makes a pipeline that runs nowhere else. A path inside the image is left alone."""
        from pathlib import Path

        from agent.skills import workspace
        home = tmp_path / "home"
        zones = {"workspace_root": tmp_path / "ws", "resources_root": tmp_path / "res",
                 "conda_envs_dir": tmp_path / "envs"}
        for fn, where in zones.items():
            monkeypatch.setattr(workspace, fn, lambda where=where: where)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        for written in (f"{zones['workspace_root']}/common_data/chr22.gtf", f"{zones['resources_root']}/reads.fq",
                        f"{zones['conda_envs_dir']}/x/bin/tool", f"{home}/Desktop/panel.bed"):
            desc = rnaseq_description()
            desc["stages"]["samtools"]["run"] = RUN["samtools"] + f" && samtools view -L {written} {{hisat2.bam}}"
            assert problems_of(desc) == [
                f"stage samtools: run names a path on this machine ({written}); a pipeline that carries a "
                f"machine path runs nowhere else. Declare it under params ({{file: …}} or {{prefix: …}}) or as "
                f"a column, and write its {{name}}"], written
        desc = rnaseq_description()
        desc["stages"]["samtools"]["run"] = RUN["samtools"] + " && ls /opt/tool/db /usr/local/share/x > /dev/null"
        assert problems_of(desc) == []

    @pytest.mark.parametrize("extra, fragment", [
        ("pip install pysam==0.22 && ", "pip install"),
        ("micromamba install -y -c bioconda bcftools && ", "micromamba install"),
        ("cp fix.py /usr/lib/python3/site-packages/tool/fix.py && ", "cp fix.py /usr/lib/python3/site-packages/tool/fix.py"),
    ])
    def test_a_command_that_changes_the_image_before_running_the_tool_is_refused(self, extra, fragment):
        """A stage runs in the frozen image as it is; what a command installs or writes into
        the image at run time is not in the image that was frozen, and a cluster's image is
        read-only."""
        desc = rnaseq_description()
        desc["stages"]["samtools"]["run"] = extra + RUN["samtools"]
        assert problems_of(desc) == [
            f"stage samtools: run modifies the image before running the tool (`{fragment}`); a stage runs in the "
            f"frozen image as it is, and on a cluster that image is read-only. Build the fix into the environment "
            f"and freeze that"]


class TestValues:
    def test_a_value_yaml_read_as_a_bool_or_a_float_is_refused_with_the_advice_to_quote_it(self):
        desc = rnaseq_description()
        desc["params"]["stranded"]["value"] = 1e-5
        desc["samples"]["columns"]["strand"] = "value"
        for row, cell in zip(desc["samples"]["rows"], (False, "no", "yes")):
            row["strand"] = cell
        desc["stages"]["htseq_count"]["run"] = RUN["htseq_count"].replace("{stranded}", "{strand} {stranded}")
        assert problems_of(desc) == [
            "samples.rows[1].strand: False was read as a bool; put the text in quotes so the command gets what "
            "you wrote",
            "param stranded: 1e-05 was read as a float; put the text in quotes so the command gets what you wrote"]
        whole = rnaseq_description()
        whole["params"]["stranded"]["value"] = 10                     # a whole number reads back as written
        assert problems_of(whole) == [] and record_of(whole).param("STRANDED").default == "10"

    def test_a_value_with_characters_a_command_line_would_read_is_refused(self):
        desc = rnaseq_description()
        desc["params"]["stranded"]["value"] = "yes && rm"
        desc["samples"]["columns"]["lane"] = "value"
        for row, cell in zip(desc["samples"]["rows"], ("L1", "L1;L2", "L3")):
            row["lane"] = cell
        desc["stages"]["hisat2"]["run"] += " --rg {lane}"
        assert problems_of(desc) == [
            "samples.rows[2].lane: 'L1;L2' is pasted into a command; use letters, digits and `_./+:,=@%-` only",
            "param stranded: 'yes && rm' is pasted into a command; use letters, digits and `_./+:,=@%-` only "
            "(longer text belongs in a file the command reads)"]


class TestUnused:
    def test_a_column_or_param_no_stage_uses_is_refused(self):
        desc = rnaseq_description()
        desc["samples"]["columns"].update({"lane": "file", "donor": "value"})
        for row in desc["samples"]["rows"]:
            row.update({"lane": "/data/lane", "donor": "d1"})
        desc["params"]["unused"] = {"value": "x"}
        assert problems_of(desc) == [
            "column lane: no stage uses {lane}",
            "column donor: no stage uses {donor}; a column a script reads from the samplesheet needs a stage that "
            "takes {samplesheet}",
            "param unused: no stage uses {unused}"]

    def test_a_value_column_no_command_names_is_read_through_the_samplesheet_and_noted(self):
        rec = de_record()
        assert rec.notes == ["column donor: no command names it; DESEQ2 read(s) it from the samplesheet",
                             "column condition: no command names it; DESEQ2 read(s) it from the samplesheet"]
        donor = next(c for c in rec.samplesheet.columns if c.name == "donor")
        assert (donor.placeholder, donor.value_kind, donor.read_by) == ("donor", "value", ["DESEQ2"])
        assert "DONOR" not in [p.name for p in rec.params]
        without_sheet = de_description()
        without_sheet["stages"]["deseq2"]["run"] = without_sheet["stages"]["deseq2"]["run"].replace(" {samplesheet}", "")
        assert problems_of(without_sheet) == [
            "column donor: no stage uses {donor}; a column a script reads from the samplesheet needs a stage that "
            "takes {samplesheet}",
            "column condition: no stage uses {condition}; a column a script reads from the samplesheet needs a "
            "stage that takes {samplesheet}"]


class TestRows:
    def test_a_row_names_exactly_the_declared_columns_and_a_unique_well_formed_sample(self):
        desc = rnaseq_description()
        rows = desc["samples"]["rows"]
        rows[0]["lane"] = "L1"
        del rows[1]["reads"]
        rows[2]["sample"] = rows[0]["sample"]
        rows.append({"sample": "_x", "reads": "/data/x.fq.gz"})
        assert problems_of(desc) == [
            "samples.rows[1]: has ['lane'], not declared under samples.columns",
            "samples.rows[2]: missing ['reads']",
            "samples.rows[3].sample: 'SRR1039508' names two rows",
            "samples.rows[4].sample: '_x' must start with a letter or digit and use only letters, digits, `.`, "
            "`_`, `-`"]

    @pytest.mark.parametrize("cell", ["", "reads/SRR1039509.fastq.gz", "/data/a b.fastq.gz",
                                      "/data/x.fastq.gz;touch", "/data/[ab].fastq.gz"])
    def test_a_file_cell_is_an_absolute_path_a_command_line_carries_as_one_word(self, cell):
        """An empty file cell is no optional input: the stage would run without its file.
        The staged file's name is pasted into the command, so the path is held to the rule
        a launch holds it to."""
        desc = rnaseq_description()
        desc["samples"]["rows"][1]["reads"] = cell
        assert problems_of(desc) == [f"samples.rows[2].reads: {cell!r} {_PATH_RULE}"]

    def test_a_columns_with_entry_is_an_ending_every_rows_file_has(self):
        desc = rnaseq_description()
        desc["samples"]["columns"]["reads"] = {"kind": "file", "with": [{".fastq.gz": ".md5"}, ".tbi"]}
        desc["samples"]["rows"][2]["reads"] = "/data/reads/SRR1039512.fq"
        assert problems_of(desc) == [
            "samples.rows[3].reads: `with` replaces the ending '.fastq.gz', which '/data/reads/SRR1039512.fq' "
            "does not have"]

    @pytest.mark.parametrize("cell", ["/data/a,b.fq.gz", '/data/"a".fq.gz', "/data/a.fq.gz "])
    def test_a_cell_samples_csv_cannot_carry_is_refused(self, cell):
        desc = rnaseq_description()
        desc["samples"]["rows"][0]["reads"] = cell
        assert problems_of(desc) == [f"samples.rows[1].reads: {cell!r} holds a comma, quote, line break or outer "
                                     f"space, which samples.csv cannot carry"]

    def test_no_rows_is_refused(self):
        desc = rnaseq_description()
        desc["samples"]["rows"] = []
        assert problems_of(desc) == [
            "samples.rows is empty: give at least one row, the sample(s) the pipeline is proven on"]


class TestParams:
    def test_a_param_is_exactly_one_of_file_prefix_value_script(self):
        desc = rnaseq_description()
        desc["params"]["gtf"] = {"file": GTF, "value": "x"}
        desc["params"]["stranded"] = {"about": "nothing given"}
        assert problems_of(desc) == ["param stranded: give exactly one of file, prefix, value, script",
                                     "param gtf: give exactly one of file, prefix, value, script"]

    def test_with_is_only_beside_a_file(self):
        desc = rnaseq_description()
        desc["params"]["hisat2_index"]["with"] = [".fai"]
        desc["params"]["stranded"]["with"] = [".x"]
        desc["samples"]["columns"]["strand"] = {"kind": "value", "with": [".tbi"]}
        for row in desc["samples"]["rows"]:
            row["strand"] = "no"
        desc["stages"]["htseq_count"]["run"] += " {strand}"
        assert problems_of(desc) == ["column strand: `with` names files beside a file; strand is a value",
                                     "param hisat2_index: `with` names files beside a `file`",
                                     "param stranded: `with` names files beside a `file`"]

    def test_a_with_entry_is_an_ending_the_file_has(self):
        desc = probe_description({"a": {"run": "x {g} > o.txt", "out": {"o": "o.txt"}}},
                                 params={"g": {"file": "/r/x.fasta",
                                               "with": [{".fa": ".dict"}, "a/b", {".a": ".b", ".c": ".d"}]}})
        assert problems_of(desc) == [
            "param g: `with` replaces the ending '.fa', which '/r/x.fasta' does not have",
            "param g: `with` entry 'a/b' is not a file-name ending",
            "param g: `with` takes an ending to append (\".fai\") or one {old ending: new ending} pair per entry, "
            "got {'.a': '.b', '.c': '.d'}"]

    def test_a_file_or_prefix_param_is_an_absolute_path(self):
        desc = rnaseq_description()
        desc["params"]["gtf"]["file"] = "chr22.gtf"
        desc["params"]["hisat2_index"]["prefix"] = "idx/chr22"
        assert problems_of(desc) == [f"param hisat2_index: 'idx/chr22' {_PATH_RULE}",
                                     f"param gtf: 'chr22.gtf' {_PATH_RULE}"]
        spaced = rnaseq_description()
        spaced["params"]["gtf"]["file"] = "/ref/my annotation.gtf"
        assert problems_of(spaced) == [f"param gtf: '/ref/my annotation.gtf' {_PATH_RULE}"]

    def test_a_script_is_an_absolute_path_or_a_name_and_its_text_and_bin_holds_one_per_name(self):
        assert problems_of(de_description(scripts_by_path=True)) == [] and problems_of(de_description()) == []
        desc = probe_description(
            {"a": {"run": "Rscript {s1} {s2} {s3} {s4} > o.txt", "out": {"o": "o.txt"}}},
            params={"s1": {"script": "plot.R"}, "s2": {"script": "/w/run.R"},
                    "s3": {"script": {"name": "run.R", "text": "x"}}, "s4": {"script": {"name": "../x.R", "text": "y"}}})
        assert problems_of(desc) == [
            "param s1: script 'plot.R' is not an absolute path; or give {script: {name: <file name>, "
            "text: <the script>}}",
            "param s4: script name '../x.R' must be a bare file name of letters, digits, `_`, `.`, `-`",
            "params ['s2', 's3']: two scripts are named 'run.R'; bin/ holds one file per name"]


class TestSizing:
    def test_cpus_mem_and_time_are_checked(self):
        desc = rnaseq_description(sized={"hisat2": {"cpus": 0, "mem": "8GB", "time": "4h"},
                                         "samtools": {"cpus": -2, "gpus": -1}})
        assert problems_of(desc) == ["stage hisat2: cpus must be 1 or more",
                                     "stage hisat2: mem '8GB' must look like 8G or 12000M",
                                     "stage hisat2: time '4h' must look like HH:MM:SS or D-HH:MM:SS",
                                     "stage samtools: cpus must be 1 or more",
                                     "stage samtools: gpus cannot be negative"]
        assert problems_of(rnaseq_description(sized={"hisat2": {"cpus": 8, "mem": "12000M",
                                                                "time": "1-04:00:00"}})) == []

    @pytest.mark.parametrize("bad, problem", [
        ("four", "stages.hisat2.cpus: Input should be a valid integer, unable to parse string as an integer"),
        (4.5, "stages.hisat2.cpus: Input should be a valid integer, got a number with a fractional part"),
    ])
    def test_a_cpus_request_that_is_not_a_whole_number_is_refused(self, bad, problem):
        assert _refusal(rnaseq_description(threads=True, sized={"hisat2": {"cpus": bad}})).problems == [problem]


class TestResults:
    def test_results_name_outputs_once_and_are_not_empty(self):
        empty = rnaseq_description()
        empty["results"] = []
        assert problems_of(empty) == [
            "results is empty: name the outputs to publish under results/, as <stage>.<output>"]
        bad = rnaseq_description()
        bad["results"] = ["hisat2.bam", "hisat2.sam", "nope", "hisat2.bam"]
        outputs = "['hisat2.bam', 'htseq_count.counts', 'samtools.bai']"
        assert problems_of(bad) == [f"results: 'hisat2.sam' is not an output; the outputs are {outputs}",
                                    f"results: 'nope' is not an output; the outputs are {outputs}",
                                    "results: an output is listed twice"]

    def test_a_description_with_no_stages_is_refused(self):
        desc = rnaseq_description()
        desc["stages"], desc["params"], desc["results"] = {}, {}, ["hisat2.bam"]
        problems = problems_of(desc)
        assert "stages is empty: a pipeline has at least one" in problems
        assert "results: 'hisat2.bam' is not an output; the outputs are []" in problems


# ── build_record: the record of a description that passes ────────────────────


class TestSamplesAndParams:
    def test_the_rows_make_the_samplesheet_after_the_row_key(self):
        rec = rnaseq_record()
        assert [c.name for c in rec.samplesheet.columns] == ["sample", "reads"]
        assert rec.samplesheet.columns[0].placeholder == "SAMPLE"
        assert "row key" in rec.samplesheet.columns[0].description
        assert [r["sample"] for r in rec.samplesheet.rows] == SAMPLES
        assert rec.samplesheet.rows[0]["reads"].endswith("SRR1039508_10K_R1.fastq.gz")
        # a per-sample value is a samplesheet cell, never a param default
        assert rec.param("READS").default is None and rec.param("SAMPLE").default is None

    def test_a_column_is_per_sample_and_a_param_is_shared_with_its_written_value(self):
        rec = rnaseq_record()
        assert rec.param("READS").kind == "per_sample"
        assert rec.param("SAMPLE").kind == "per_sample"
        assert rec.param("STRANDED").kind == "shared"
        assert rec.param("STRANDED").default == "reverse"
        assert rec.param("STRANDED").value_kind == "value"
        assert rec.param("GTF").kind == "shared" and rec.param("GTF").default == GTF

    def test_a_prefix_a_file_and_a_value_keep_their_kind_and_their_authors_words(self):
        rec = rnaseq_record()
        idx = rec.param("HISAT2_INDEX")
        assert (idx.kind, idx.value_kind, idx.default, idx.description) == (
            "shared", "prefix", INDEX, "HISAT2 index prefix")
        assert rec.param("GTF").value_kind == "path"
        assert rec.param("STRANDED").value_kind == "value"
        assert rec.param("READS").description == "single-end reads"

    def test_a_prefix_param_is_staged_as_the_family_of_files_named_after_it(self):
        rec = rnaseq_record()
        assert rec.param("HISAT2_INDEX").value_kind == "prefix"
        main = render_nextflow(rec)["main.nf"]
        assert 'files("${params.hisat2_index}*")' in main and "${file(params.hisat2_index).name}" in main

    def test_one_row_makes_a_one_row_samplesheet(self):
        rec = rnaseq_record(["SRR1039508"], name="one")
        assert [c.name for c in rec.samplesheet.columns] == ["sample", "reads"]
        assert rec.samplesheet.rows == [{"sample": "SRR1039508", "reads": "/data/reads/SRR1039508_10K_R1.fastq.gz"}]
        assert rec.param("READS").kind == "per_sample"
        assert rec.param("STRANDED").kind == "shared"
        assert all(s.scope == "per_sample" for s in rec.stages)

    def test_the_description_is_kept_verbatim(self):
        desc = de_description()
        rec = record_of(desc)
        assert rec.description == de_description()
        assert rec.name == "rnaseq_counts_de" and rec.version == "1"


class TestStages:
    def test_each_stage_becomes_its_upper_case_name_with_its_command_bound(self):
        rec = rnaseq_record()
        assert [(s.name, s.index, s.scope) for s in rec.stages] == [
            ("HISAT2", 0, "per_sample"), ("SAMTOOLS", 1, "per_sample"), ("HTSEQ_COUNT", 2, "per_sample")]
        assert [s.commands for s in rec.stages] == [
            ["hisat2 -p 4 -x {HISAT2_INDEX} -U {READS} | samtools sort -o aligned.bam"],
            ["samtools index aligned.bam"],
            ["htseq-count -s {STRANDED} -f bam aligned.bam {GTF} > {SAMPLE}.counts.tsv"]]
        assert [s.tool for s in rec.stages] == ["hisat2", "samtools", "htseq-count"]

    def test_a_cohort_stage_reading_a_per_sample_output_collects_every_samples_copy(self):
        rec = de_record()
        merge = rec.stage("MERGE_COUNTS")
        assert (merge.index, merge.scope) == (3, "cohort")
        assert merge.commands == ["Rscript {MERGE_SCRIPT} {HTSEQ_COUNT_COUNTS} counts_matrix.tsv"]
        assert merge.inputs == [
            pr.StageInput(name="HTSEQ_COUNT_COUNTS", origin="collect", from_stage="HTSEQ_COUNT",
                          artifact="{SAMPLE}.counts.tsv"),
            pr.StageInput(name="MERGE_SCRIPT", origin="param", from_stage=None, artifact=None)]

    def test_artifacts_flow_by_name_between_stages_and_results_decide_what_is_published(self):
        rec = rnaseq_record()
        align = rec.stage("HISAT2")
        assert [(o.name, o.artifact) for o in align.outputs] == [("bam", "aligned.bam")]
        assert align.outputs[0].consumed_by == ["SAMTOOLS", "HTSEQ_COUNT"]
        idx = rec.stage("SAMTOOLS")
        assert [i.name for i in idx.inputs] == ["aligned.bam"]
        assert idx.inputs[0].from_stage == "HISAT2"
        assert [(o.name, o.artifact) for o in idx.outputs] == [("bai", "aligned.bam.bai")]
        # results: [hisat2.bam, htseq_count.counts] — the index is written, not published
        assert [(o.artifact, o.published) for s in rec.stages for o in s.outputs] == [
            ("aligned.bam", True), ("aligned.bam.bai", False), ("{SAMPLE}.counts.tsv", True)]

    @pytest.mark.parametrize("counts", ["{sample}.counts.tsv", "*.counts.tsv"])
    def test_only_the_outputs_results_names_are_published(self, counts):
        """Named after the sample or by a pattern: the counts are the result; the BAM and
        its index stay in the work directory."""
        desc = rnaseq_description()
        desc["stages"]["htseq_count"]["out"]["counts"] = counts
        desc["results"] = ["htseq_count.counts"]
        rec = record_of(desc)
        assert [(o.artifact, o.published) for s in rec.stages for o in s.outputs] == [
            ("aligned.bam", False), ("aligned.bam.bai", False), (counts.replace("{sample}", "{SAMPLE}"), True)]

    def test_the_count_stage_sees_params_columns_and_artifacts(self):
        rec = rnaseq_record()
        count = rec.stage("HTSEQ_COUNT")
        by_name = {i.name: i for i in count.inputs}
        assert by_name["STRANDED"].origin == "param"
        assert by_name["GTF"].origin == "param"
        assert by_name["SAMPLE"].origin == "column"
        assert by_name["aligned.bam"].origin == "stage" and by_name["aligned.bam"].from_stage == "HISAT2"
        assert "aligned.bam.bai" not in by_name                 # a stage reads what its command names
        assert [o.artifact for o in count.outputs] == ["{SAMPLE}.counts.tsv"]
        assert rec.param("STRANDED").used_by == ["HTSEQ_COUNT"]
        assert rec.param("SAMPLE").used_by == ["HTSEQ_COUNT"]          # through the output's file name

    def test_files_that_travel_together_are_all_staged_for_the_stage_that_names_them(self):
        desc = probe_description(
            {"align": {"run": "bwa mem {ref} {r1} | samtools sort -o {sample}.bam && samtools index {sample}.bam",
                       "out": {"bam": ["{sample}.bam", "{sample}.bam.bai"]}},
             "flagstat": {"run": "samtools flagstat {align.bam} > {sample}.flagstat.txt",
                          "out": {"stats": "{sample}.flagstat.txt"}}},
            columns={"r1": "file"}, rows=[{"sample": "s1", "r1": "/data/s1.fq.gz"}],
            params={"ref": {"prefix": "/refs/chr22.fa"}})
        rec = record_of(desc)
        flagstat = rec.stage("FLAGSTAT")
        assert flagstat.commands == ["samtools flagstat {SAMPLE}.bam > {SAMPLE}.flagstat.txt"]
        assert [(i.name, i.origin, i.from_stage) for i in flagstat.inputs if i.origin == "stage"] == [
            ("{SAMPLE}.bam", "stage", "ALIGN"), ("{SAMPLE}.bam.bai", "stage", "ALIGN")]
        assert [(o.name, o.artifact, o.consumed_by, o.published) for o in rec.stage("ALIGN").outputs] == [
            ("bam", "{SAMPLE}.bam", ["FLAGSTAT"], True), ("bam", "{SAMPLE}.bam.bai", ["FLAGSTAT"], True)]

    def test_every_stage_names_the_image_of_its_frozen_environment(self):
        rec = rnaseq_record()
        for s in rec.stages:
            assert s.image_digest == DIGEST
            assert s.image == ENVS[ENV_NAME]["image"]
            assert s.request_key == REQUEST_KEY
        assert rec.env_digests == [DIGEST]

    def test_a_stage_is_requested_as_the_description_sizes_it(self):
        r = rnaseq_record().stage("HISAT2").resources
        assert (r.cpus, r.mem, r.time, r.gpus, r.requested_by) == (None, None, None, 0, "default")
        rec = rnaseq_record(sized={"hisat2": {"cpus": 8, "mem": "32G", "time": "4:00:00"}})
        r2 = rec.stage("HISAT2").resources
        assert (r2.cpus, r2.mem, r2.time, r2.requested_by) == (8, "32G", "4:00:00", "caller")
        assert rec.stage("SAMTOOLS").resources.requested_by == "default"

    def test_a_stage_naming_an_environment_that_is_not_frozen_is_refused(self):
        with pytest.raises(pr.PipelineRefusal) as e:
            de_record(envs={ENV_NAME: ENVS[ENV_NAME]})
        assert e.value.code == "pipeline.env_not_frozen"
        assert e.value.error == ("stage(s) name environment(s) ['rnaseq_de'], which are not frozen here; the frozen "
                                 "ones are ['rnaseq_cli']")
        assert e.value.remedy == "freeze the environment first, or name one that is frozen"


class TestScripts:
    def test_a_script_given_by_path_is_carried_with_its_text_and_where_it_was_read(self):
        rec = de_record(scripts_by_path=True)
        assert [(sc.param, sc.name, sc.read_from, sc.content, sc.sha256) for sc in rec.scripts] == [
            ("MERGE_SCRIPT", "merge_counts.R", "/data/de/scripts/merge_counts.R", MERGE_TEXT,
             hashlib.sha256(MERGE_TEXT.encode()).hexdigest()),
            ("DESEQ2_SCRIPT", "deseq2.R", "/data/de/scripts/deseq2.R", DESEQ2_TEXT,
             hashlib.sha256(DESEQ2_TEXT.encode()).hexdigest())]
        p = rec.param("DESEQ2_SCRIPT")
        assert (p.kind, p.value_kind, p.default, p.used_by) == ("shared", "path", "bin/deseq2.R", ["DESEQ2"])

    def test_a_script_given_as_text_has_no_path_it_was_read_from(self):
        rec = de_record()
        assert [(sc.name, sc.read_from, sc.content) for sc in rec.scripts] == [
            ("merge_counts.R", None, MERGE_TEXT), ("deseq2.R", None, DESEQ2_TEXT)]
        assert rec.param("MERGE_SCRIPT").default == "bin/merge_counts.R"

    def test_a_script_given_by_path_whose_text_was_not_handed_in_is_refused(self):
        with pytest.raises(pr.PipelineRefusal) as e:
            de_record(scripts_by_path=True, scripts={})
        assert e.value.code == "pipeline.script_unread"
        assert e.value.error == "param merge_script: the text of /data/de/scripts/merge_counts.R was not read"
        assert e.value.remedy == ("the script must be a readable text file on this machine, or be given as "
                                  "{name, text}")


class TestIndexFiles:
    def test_with_names_index_files_on_the_param_and_the_column_and_the_generator_stages_them(self):
        desc = probe_description(
            {"haplotypecaller": {"run": "gatk HaplotypeCaller -R {ref} -I {bam} -O {sample}.g.vcf",
                                 "out": {"gvcf": "{sample}.g.vcf"}}},
            columns={"bam": {"kind": "file", "with": [".bai"]}},
            rows=[{"sample": s, "bam": f"/data/{s}.bam"} for s in ("p1", "p2")],
            params={"ref": {"file": "/refs/chr22.fa", "with": [".fai", {".fa": ".dict"}]}})
        rec = record_of(desc)
        assert rec.param("REF").index_files == [pr.IndexFile(strip="", add=".fai"),
                                                pr.IndexFile(strip=".fa", add=".dict")]
        bam = next(c for c in rec.samplesheet.columns if c.name == "bam")
        assert bam.index_files == rec.param("BAM").index_files == [pr.IndexFile(strip="", add=".bai")]
        main = render_nextflow(rec)["main.nf"]
        assert ("[file(params.ref + '.fai', checkIfExists: true), "
                "file(params.ref.replaceFirst(/\\.fa$/, '.dict'), checkIfExists: true)]") in main
        assert "[file(r.bam + '.bai', checkIfExists: true)]" in main


class TestSamplesheet:
    def test_one_rendering_header_then_the_rows(self):
        rec = rnaseq_record()
        lines = pr.render_samplesheet(rec).splitlines()
        assert lines[0] == "sample,reads"
        assert lines[1] == "SRR1039508,/data/reads/SRR1039508_10K_R1.fastq.gz"
        assert len(lines) == 4
        one = rnaseq_record(["SRR1039508"], name="one")
        assert pr.render_samplesheet(one) == "sample,reads\nSRR1039508,/data/reads/SRR1039508_10K_R1.fastq.gz\n"


def _round_trip(rec: pr.PipelineRecord, tmp_path) -> pr.PipelineRecord:
    path = tmp_path / pr.RECORD_FILENAME
    path.write_text(pr.record_yaml(rec))
    return pr.load_pipeline_record(path)


class TestRecordOnDisk:
    def test_round_trips_through_yaml(self, tmp_path):
        rec = rnaseq_record()
        assert _round_trip(rec, tmp_path) == rec

    def test_the_defaults_table_states_every_unsaid_thing_with_its_source(self):
        rec = rnaseq_record()
        assert [d.key for d in rec.defaults] == ["publish", "resume", "errors", "cache", "queue_size", "submit_rate",
                                                 "run_records", "cleanup", "sheet_preflight", "resources"]
        values = {d.key: d.value for d in rec.defaults}
        assert values["queue_size"] == "500 jobs queued or running at once on the cluster"
        assert values["submit_rate"] == "100/1min: at most 100 SLURM submissions a minute"
        assert {d.source for d in rec.defaults} <= {"default", "caller"}
        # as nextflow.config sets it (errorStrategy: 'ignore' for a task that began, 'finish' for one that
        # never did; failOnIgnore)
        assert values["errors"] == (
            "a sample that fails stops only itself: every other sample runs to the end and the run then ends "
            "as failed; a task that never started (its job refused by the scheduler, or cancelled in the queue) "
            "stops the run, what is running finishing first; `-resume` runs what failed and what follows it; "
            "no retries")
        assert values["run_records"] == (
            "one directory per run, runs/<timestamp>/, never overwritten: params.json (every param as resolved), "
            "samples.csv as read, trace.txt (every task), report.html, timeline.html")
        srcs = {d.key: d.source for d in rec.defaults}
        assert srcs["publish"] == "caller" and srcs["resources"] == "default"
        sized = rnaseq_record(sized={"hisat2": {"cpus": 8}})
        assert {d.key: d.source for d in sized.defaults}["resources"] == "caller"


class TestCpus:
    """`{cpus}` is the stage's CPU request: a `cpus` param bound to `task.cpus`, never a
    column or a params.yaml value, so the command and the request cannot disagree."""

    def test_cpus_is_a_cpus_param_bound_to_the_request_of_the_stage_that_names_it(self):
        rec = rnaseq_record(threads=True)
        p = rec.param("CPUS")
        assert (p.kind, p.value_kind, p.default) == ("cpus", "value", None)
        assert p.used_by == ["HISAT2"]
        assert [c.name for c in rec.samplesheet.columns] == ["sample", "reads"]       # not a column
        r = rec.stage("HISAT2").resources
        assert (r.cpus, r.mem, r.time, r.requested_by, r.threads_slot) == (None, None, None, "default", "CPUS")
        assert {i.name: i.origin for i in rec.stage("HISAT2").inputs}["CPUS"] == "request"
        for name in ("SAMTOOLS", "HTSEQ_COUNT"):
            rr = rec.stage(name).resources
            assert (rr.cpus, rr.requested_by, rr.threads_slot) == (None, "default", None)
        assert rec.stage("HISAT2").commands == [
            RUN_THREADS["hisat2"].replace("{cpus}", "{CPUS}").replace("{hisat2_index}", "{HISAT2_INDEX}")
            .replace("{reads}", "{READS}")]

    def test_a_sized_stage_requests_its_cpus_and_keeps_the_placeholder(self):
        r = rnaseq_record(threads=True, sized={"hisat2": {"cpus": 8}}).stage("HISAT2").resources
        assert (r.cpus, r.requested_by, r.threads_slot) == (8, "caller", "CPUS")
        r = rnaseq_record(threads=True, sized={"hisat2": {"mem": "32G"}}).stage("HISAT2").resources
        assert (r.cpus, r.mem, r.requested_by, r.threads_slot) == (None, "32G", "caller", "CPUS")

    def test_a_literal_count_stays_in_the_command_and_nothing_is_bound_to_the_request(self):
        rec = rnaseq_record()
        assert all(p.kind != "cpus" for p in rec.params)
        assert all(s.resources.threads_slot is None and s.resources.requested_by == "default" for s in rec.stages)
        assert "-p 4" in rec.stage("HISAT2").commands[0]

    def test_samplesheet_is_a_samplesheet_param_handed_to_the_stage_that_names_it(self):
        rec = de_record()
        p = rec.param("SAMPLESHEET")
        assert (p.kind, p.value_kind, p.default, p.used_by) == ("samplesheet", "path", None, ["DESEQ2"])
        assert [(i.name, i.origin) for i in rec.stage("DESEQ2").inputs if i.name == "SAMPLESHEET"] == [
            ("SAMPLESHEET", "samplesheet")]
        assert all(p.kind != "samplesheet" for p in rnaseq_record().params)

    def test_the_cpus_param_round_trips_through_yaml(self, tmp_path):
        rec = rnaseq_record(threads=True)
        assert _round_trip(rec, tmp_path) == rec


class TestClusterFields:
    def test_the_env_name_and_the_sif_path_ride_on_every_stage_of_that_env(self):
        rec = rnaseq_record(sif_paths={REQUEST_KEY: "/cluster/containers/rnaseq_cli_48ac8c5b25d2.sif"},
                            compute_env="hpc", modules=["apptainer/1.5.0"])
        for st in rec.stages:
            assert st.env_name == ENV_NAME
            assert st.sif_path == "/cluster/containers/rnaseq_cli_48ac8c5b25d2.sif"
        assert (rec.compute_env, rec.modules) == ("hpc", ["apptainer/1.5.0"])

    def test_without_a_cluster_the_fields_are_stated_absent(self):
        rec = rnaseq_record()
        assert all(st.env_name == ENV_NAME and st.sif_path is None for st in rec.stages)
        assert (rec.compute_env, rec.modules) == (None, [])


class TestLocalRuntime:
    def test_how_this_machine_provides_nextflow_rides_on_the_record(self, tmp_path):
        rt = pr.LocalRuntime(activate="/checkout/scripts/activate.sh", nextflow="/checkout/.conda_runtime/bin/nextflow")
        rec = rnaseq_record(local_runtime=rt)
        assert rec.local_runtime == rt
        assert _round_trip(rec, tmp_path).local_runtime == rt

    def test_an_absent_nextflow_is_stated_not_guessed(self):
        rt = pr.LocalRuntime(activate="/checkout/scripts/activate.sh", nextflow=None)
        assert rnaseq_record(local_runtime=rt).local_runtime.nextflow is None
        assert rnaseq_record().local_runtime is None
