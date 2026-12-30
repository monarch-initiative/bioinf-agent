// pipeline mapped_reads, generated from its description (.pipeline/pipeline.yaml) — edit params.yaml / samples.csv, not this file
// 4 stage(s), 3 per-sample stage(s) run once per samples.csv row and 1 cohort stage(s) run once over every row; every process runs its command as the description states it, with the placeholders bound.

nextflow.enable.dsl = 2

// index — a prefix naming a family of files; used by ALIGN.
// The default is the value the pipeline was proven with.
params.index = '<resources>/core_test_data_hg38/genome/chr22.fa'
// min_mapq — a value; used by COUNT.
// The default is the value the pipeline was proven with.
params.min_mapq = 10
// combine_script — a path; a script, bin/combine.sh beside this file — edit it there; used by TABLE.
// The default is the script the pipeline was proven with, copied beside this file.
params.combine_script = 'bin/combine.sh'
// The samplesheet: one row per sample, columns sample, r1, r2, assay.
params.samplesheet = 'samples.csv'
// Where published outputs land, one directory per sample, shared by every stage; a cohort stage publishes flat into it.
params.outdir = 'results'
// How outputs are published: copy, or link (a hard link, so no second copy on disk; results/ and work/ must share a filesystem).
params.publish_dir_mode = 'copy'

// plain_sheet(sheet): the samplesheet, rewritten where it is as plain lines when a spreadsheet saved it
// (a byte-order mark, Windows or old-Mac line endings, no newline after the last row), so a script that
// reads the file finds the values Nextflow's own reader finds. A sheet that is plain already is not touched.
def plain_sheet(sheet) {
    def held = new String(sheet.bytes, 'ISO-8859-1')   // one character per byte
    def marked = held.length() >= 3 && [0xEF, 0xBB, 0xBF] == (0..2).collect { held.codePointAt(it) }
    def plain = (marked ? held.substring(3) : held).replace('\r\n', '\n').replace('\r', '\n')
    if (plain && !plain.endsWith('\n')) plain += '\n'
    if (plain == held || held.indexOf(0) >= 0) return   // plain already, or no text this can read (UTF-16)
    try { sheet.bytes = plain.getBytes('ISO-8859-1') }
    catch (IOException e) {
        error "${sheet} was saved by a spreadsheet (a byte-order mark, carriage returns or no last newline) " +
            "and cannot be rewritten here (${e}): save it as plain text with Unix line endings"
    }
    log.info "${sheet.name}: rewritten as plain lines (it was saved by a spreadsheet)\n"
}

// checksum_of(files): one checksum of what the named files hold. A stage that reads the samplesheet or
// calls a script takes it as an input, so -resume runs that stage again after an edit to one of them,
// also an edit that leaves the file's size as it was.
def checksum_of(List files) {
    files.collect { f -> file(f, checkIfExists: true).bytes.sha256() }.join(' ')
}

// every_row(files): what a cohort stage takes from a per-sample stage: every row's files, in one list.
// Nothing when a row's task failed on the way, so a cohort stage runs over every row of the samplesheet
// or not at all. To run it over fewer samples, launch with a samplesheet that leaves the others out.
def every_row(files) {
    def n_rows = file(params.samplesheet, checkIfExists: true).splitCsv(header: true).size()
    files.map { meta, f -> f }.collect(flat: false).filter { it.size() == n_rows }.map { it.flatten() }
}

// keep_inputs(inputs, outputs): a task's input files are linked into the directory it runs in, under
// their own names, and the stage writes its outputs there by name. An input named like an output would be
// written over, where it lives, through the link: such a run stops here, before the command runs.
def keep_inputs(List inputs, List outputs) {
    def named = inputs.flatten().collect { it.name }
    def hit = outputs.collect { it.toString() }.find { it in named }
    if (hit) error "an input file is named ${hit}, and ${hit} is a file this stage writes: its command would " +
        "write over the input where it lives. Rename the input file, or give the output another name in the description."
}

// stage 1 of 4 · bwa · image sha256:c5d0c7ca366aa58f479e01f50cc99c35b6707c7e6d87fb919e7cd03a21ff4e89
process ALIGN {
    tag { meta.sample }

    input:
    tuple val(meta), path(r1), path(r2)
    path index_files

    output:
    tuple val(meta), path("${meta.sample}.sam"), emit: sam

    script:
    keep_inputs([r1, r2, index_files], ["${meta.sample}.sam"])
    """
    bwa mem -t ${task.cpus} ${file(params.index).name} ${r1} ${r2} > ${meta.sample}.sam
    """
}

// stage 2 of 4 · samtools · image sha256:d1585753f42f3b89a3c64bcb4bf8f5553befd15c1b388d954a8b995e21ecf9a1
process SORT {
    tag { meta.sample }
    publishDir { "${params.outdir}/${meta.sample}" }, mode: params.publish_dir_mode, overwrite: true

    input:
    tuple val(meta), path("${meta.sample}.sam")

    output:
    tuple val(meta), path("${meta.sample}.bam"), emit: bam
    tuple val(meta), path("${meta.sample}.bam.bai"), emit: bam_bai

    script:
    """
    samtools sort -o ${meta.sample}.bam ${meta.sample}.sam && samtools index ${meta.sample}.bam
    """
}

// stage 3 of 4 · samtools · image sha256:d1585753f42f3b89a3c64bcb4bf8f5553befd15c1b388d954a8b995e21ecf9a1
process COUNT {
    tag { meta.sample }
    publishDir { "${params.outdir}/${meta.sample}" }, mode: params.publish_dir_mode, overwrite: true

    input:
    tuple val(meta), path("${meta.sample}.bam"), path("${meta.sample}.bam.bai")

    output:
    tuple val(meta), path("${meta.sample}.mapped.txt"), emit: mapped_txt

    script:
    """
    samtools view -c -q ${params.min_mapq} ${meta.sample}.bam > ${meta.sample}.mapped.txt
    """
}

// stage 4 of 4 · bash combine.sh · image sha256:d1585753f42f3b89a3c64bcb4bf8f5553befd15c1b388d954a8b995e21ecf9a1
// A cohort stage: runs ONCE, over every row, after COUNT has finished for every sample; not at all when a sample failed on the way (every_row).
process TABLE {
    publishDir { "${params.outdir}" }, mode: params.publish_dir_mode, overwrite: true

    input:
    path 'count_mapped/*'       // every row's <sample>.mapped.txt, from COUNT, in one directory
    path samplesheet            // the samplesheet itself, as this run read it
    path combine_script
    val content_checksum        // what samplesheet and combine_script hold: -resume runs this stage again after an edit

    output:
    path('mapped_reads.tsv'), emit: mapped_reads_tsv

    script:
    keep_inputs([samplesheet, combine_script], ['mapped_reads.tsv'])
    """
    bash ${combine_script} count_mapped ${samplesheet} > mapped_reads.tsv
    """
}

workflow {
    if (workflow.profile.tokenize(',').contains('slurm') && !(workflow.container instanceof Map ? ['ALIGN', 'SORT', 'COUNT', 'TABLE'].every { workflow.container[it] } : workflow.container))
        error "nextflow.config, profile slurm: process.container is empty; set it to the .sif built from image sha256:c5d0c7ca366aa58f479e01f50cc99c35b6707c7e6d87fb919e7cd03a21ff4e89, sha256:d1585753f42f3b89a3c64bcb4bf8f5553befd15c1b388d954a8b995e21ecf9a1"
    plain_sheet(file(params.samplesheet, checkIfExists: true))   // before anything reads it
    // runs/<stamp>/: every param as resolved and the samplesheet as read, written before
    // any task runs; nextflow.config writes trace.txt, report.html and timeline.html there.
    // The stamp is left out of params.json so the file re-runs as -params-file.
    run_dir = file("runs/${params.run_stamp}")
    run_dir.mkdirs()
    file(params.samplesheet, checkIfExists: true).copyTo(run_dir.resolve('samples.csv'))
    run_dir.resolve('params.json').text = groovy.json.JsonOutput.prettyPrint(groovy.json.JsonOutput.toJson(params.findAll { k, v -> k != 'run_stamp' }))
    log.info "run records: runs/${params.run_stamp}/\n"

    rows = channel.fromPath(params.samplesheet, checkIfExists: true)
        .splitCsv(header: true)
        .map { r -> tuple([sample: r.sample], file(r.r1, checkIfExists: true), file(r.r2, checkIfExists: true)) }   // one (meta, r1, r2) per samples.csv row

    ALIGN(rows, files("${params.index}*"))
    SORT(ALIGN.out.sam)
    COUNT(SORT.out.bam.join(SORT.out.bam_bai))   // .join() on meta: (meta, {SAMPLE}.bam) + (meta, {SAMPLE}.bam.bai) -> (meta, {SAMPLE}.bam, {SAMPLE}.bam.bai)
    TABLE(every_row(COUNT.out.mapped_txt), file(params.samplesheet, checkIfExists: true), file(params.combine_script), checksum_of([params.samplesheet, params.combine_script]))   // runs once, after every row's <sample>.mapped.txt from COUNT
}
