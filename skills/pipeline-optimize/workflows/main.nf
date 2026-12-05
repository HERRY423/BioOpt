nextflow.enable.dsl = 2

params.input = null
params.outdir = 'results'
params.shards = 4
params.gap = 4096

process SCATTER {
    cpus 1
    memory '256 MB'
    input:
    path targets
    path fai
    path source
    val n
    output:
    path 'shards'
    script:
    """
    bioopt pipeline scatter '$targets' --fai '$fai' --shards $n --vcf '$source' --out shards
    """
}

process PROJECT {
    tag "$id"
    cpus 1
    memory '256 MB'
    input:
    tuple val(id), path(bed)
    path plan
    path source
    path index
    path fai
    val gap
    output:
    path "$id"
    script:
    """
    bioopt pipeline project '$source' '$bed' --fai '$fai' --gap $gap --source-lock '$plan/shards.json' --out '$id'
    """
}

process GATHER {
    cpus 1
    memory '256 MB'
    publishDir params.outdir, mode: 'copy', overwrite: true
    input:
    path shards
    path parts, stageAs: 'parts/*'
    path fai
    output:
    path 'gathered'
    script:
    """
    bioopt pipeline gather --shards '$shards' --parts parts --fai '$fai' --out gathered
    """
}

workflow {
    if (!params.input) error 'Provide --input with the indexed VCF, targets.bed and reference.fa.fai'
    def source = file("${params.input}/calls.vcf.gz", checkIfExists: true)
    def csi = file("${source}.csi")
    def index = csi.exists() ? csi : file("${source}.tbi", checkIfExists: true)
    def fai = file("${params.input}/reference.fa.fai", checkIfExists: true)
    def targets = file("${params.input}/targets.bed", checkIfExists: true)
    def plan = SCATTER(targets, fai, source, params.shards as int)
    def beds = plan.flatMap { dir ->
        dir.toFile().listFiles().findAll { it.name.endsWith('.bed') }.sort { it.name }.collect {
            tuple(it.name - '.bed', it.toPath())
        }
    }
    def parts = PROJECT(beds, plan, source, index, fai, params.gap as int)
    GATHER(plan, parts.collect(), fai)
}
