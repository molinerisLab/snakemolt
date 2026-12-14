rule step1:
    input: config["input"]
    output: "results/m/a.txt"
    params: k=config["step1"]["k"]
    conda: "../envs/tool.yaml"
    shell: "sleep ${{P0_SLEEP:-0}}; echo k={params.k} > {output}; cat {input} >> {output}"

rule step2:
    input: "results/m/a.txt"
    output: "results/m/b.txt"
    params: t=config["step2"]["t"]
    shell: "cat {input} > {output}; echo t={params.t} >> {output}"

rule step3:
    input: "results/m/b.txt"
    output: "results/m/c.txt"
    script: "../scripts/s.py"
