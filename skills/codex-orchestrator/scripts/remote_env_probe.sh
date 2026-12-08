#!/bin/sh

printf '%s\n' '=== HOST ==='
hostname
uname -srm
id -un
pwd

printf '\n%s\n' '=== PYTHON ==='
for python_cmd in python3 python; do
    if command -v "$python_cmd"; then
        "$python_cmd" --version 2>&1
    else
        printf '%s: not found\n' "$python_cmd"
    fi
done
if [ -x /opt/conda/bin/python ]; then
    printf '%s\n' '/opt/conda/bin/python'
    /opt/conda/bin/python --version 2>&1
fi

printf '\n%s\n' '=== ACCELERATOR ==='
for accelerator in ppu-smi nvidia-smi; do
    acc_bin=$(command -v "$accelerator" 2>/dev/null || :)
    if [ -z "$acc_bin" ]; then
        case $accelerator in
            ppu-smi)
                for cand in /usr/local/PPU_SDK/ppu-smi/bin/ppu-smi /usr/local/PPU_SDK/bin/ppu-smi; do
                    if [ -x "$cand" ]; then acc_bin=$cand; break; fi
                done ;;
            nvidia-smi)
                for cand in /usr/local/nvidia/bin/nvidia-smi /usr/bin/nvidia-smi; do
                    if [ -x "$cand" ]; then acc_bin=$cand; break; fi
                done ;;
        esac
    fi
    if [ -n "$acc_bin" ]; then
        printf '%s (%s):\n' "$accelerator" "$acc_bin"
        "$acc_bin" 2>&1 | head -n 25
    else
        printf '%s: not found\n' "$accelerator"
    fi
done

printf '\n%s\n' '=== LOADER_ENV ==='
LC_ALL=C awk 'BEGIN {
    for (name in ENVIRON) {
        if (name ~ /^(PATH|LD_LIBRARY_PATH|LD_PRELOAD|PYTHONPATH|CONDA_DEFAULT_ENV|VIRTUAL_ENV)$/ ||
            (name ~ /^(CUDA|PPU|ASCEND|TORCH|NCCL|HCCL)_[A-Za-z0-9_]*$/ &&
             toupper(name) !~ /(TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|(^|_)KEYS?(_|$))/)) {
            value = ENVIRON[name]
            gsub(/[[:cntrl:]]/, " ", value)
            print name "=" value
        }
    }
}' | LC_ALL=C sort
if [ -f /usr/local/PPU_SDK/envsetup.sh ]; then
    printf '%s\n' 'PPU_SDK_ENVSETUP=/usr/local/PPU_SDK/envsetup.sh (not sourced in non-login sh)'
fi

if [ -n "${1:-}" ]; then
    printf '\n%s\n' '=== LOG_TAIL ==='
    if [ -f "$1" ] && [ -r "$1" ]; then
        tail_lines=${2:-40}
        # Remove leading zeroes before checking the range 1 through 200.
        tail_lines=${tail_lines#"${tail_lines%%[!0]*}"}
        case $tail_lines in
            [1-9]|[1-9][0-9]|1[0-9][0-9]|200) ;;
            *) tail_lines=40 ;;
        esac
        tail -n "$tail_lines" < "$1" || :
    else
        printf 'Log missing or unreadable: %s\n' "$1"
    fi
fi
