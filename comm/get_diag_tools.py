from .ssh_ops import callcmd

#svn log -l 1 -v {svn_url}fw_versions/{platform}/{projectname}
def check_diag_tools_version(svn_url):
    output = callcmd(f'svn log -l 1 -v {svn_url}software/tools/diagnostics/debug')
    if output:
        for line in output.splitlines():
            line = line.strip()
            if 'Changed path:' in line:
                version = line.split('/')[-1]
                return version
    return None
