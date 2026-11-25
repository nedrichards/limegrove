project('limegrove', version: files('limegrove/VERSION'), meson_version: '>=1.3', license: 'GPL-3.0-or-later')

python = import('python').find_installation('python3')
if not python.language_version().version_compare('>=3.14')
  error('Limegrove requires Python 3.14 or newer')
endif
app_id = 'com.nedrichards.Limegrove'
app_data = get_option('prefix') / get_option('datadir') / 'limegrove'

install_subdir('limegrove', install_dir: app_data, exclude_directories: ['__pycache__'])
vulkan_sdr = get_option('vulkan_sdr').disable_auto_if(host_machine.system() != 'linux')
if add_languages('c', native: false, required: vulkan_sdr)
  vulkan = dependency('vulkan', required: vulkan_sdr)
  gst_video = dependency('gstreamer-video-1.0', version: '>=1.24', required: vulkan_sdr)
  gst_allocators = dependency('gstreamer-allocators-1.0', required: vulkan_sdr)
  gst_codecparsers = dependency('gstreamer-codecparsers-1.0', version: '>=1.24', required: vulkan_sdr)
  glslc = find_program('glslc', required: vulkan_sdr)
  if vulkan.found() and gst_video.found() and gst_allocators.found() and gst_codecparsers.found() and glslc.found()
    hlg_shader = custom_target(
      'hlg-spirv',
      input: 'native/hlg.comp',
      output: 'hlg_spirv.h',
      command: [glslc, '-O', '-DLIMEGROVE_PLAYBACK_SHADER', '-mfmt=c', '@INPUT@', '-o', '@OUTPUT@'],
    )
    shared_module(
      'gstlimegrove',
      ['native/gstlimegrove.c', 'native/vulkan_hlg.c', hlg_shader],
      dependencies: [vulkan, gst_video, gst_allocators, gst_codecparsers],
      install: true,
      install_dir: app_data / 'limegrove',
    )
  endif
endif
install_data('COPYING', install_dir: get_option('datadir') / 'licenses' / meson.project_name())
launcher_data = configuration_data()
launcher_data.set('APP_DATA', app_data)
launcher_data.set('PYTHON', python.full_path())
configure_file(
  input: 'data/limegrove.in',
  output: 'limegrove',
  configuration: launcher_data,
  install: true,
  install_dir: get_option('bindir'),
)
configure_file(
  input: 'data/' + app_id + '.desktop',
  output: app_id + '.desktop',
  copy: true,
  install: true,
  install_dir: get_option('datadir') / 'applications',
)
install_data(
  'data/' + app_id + '.metainfo.xml',
  install_dir: get_option('datadir') / 'metainfo',
)
install_data(
  'data/' + app_id + '.svg',
  install_dir: get_option('datadir') / 'icons' / 'hicolor' / 'scalable' / 'apps',
)
test(
  'offline',
  python,
  args: ['-m', 'unittest', 'discover', '-s', meson.project_source_root() / 'tests'],
  env: ['PYTHONPATH=' + meson.project_source_root()],
  timeout: 120,
)
