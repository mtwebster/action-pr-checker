project('action-pr-checker', version: '0.1.0')

bindir = get_option('bindir')
datadir = get_option('datadir')
user_configdir = get_option('user-configdir')

if user_configdir == ''
    error('user-configdir must be set (e.g. -Duser-configdir=$HOME/.config)')
endif

# Install main script as executable
install_data('src/action-pr-checker.py',
    install_dir: bindir,
    rename: 'action-pr-checker',
    install_mode: 'rwxr-xr-x')

# Install context doc and example config
install_data('data/nemo-action-context.md',
    install_dir: datadir / 'action-pr-checker')
install_data('data/config.yml.example',
    install_dir: datadir / 'action-pr-checker')

# Systemd user service (substitute install paths)
conf = configuration_data()
conf.set('bindir', get_option('prefix') / bindir)
configure_file(
    input: 'data/action-pr-checker.service.in',
    output: 'action-pr-checker.service',
    configuration: conf,
    install_dir: user_configdir / 'systemd' / 'user')
