# Klipper's config for the Python module. The boards and pins are those of the
# macros in config/, and nix/tests/module-config.nix checks that they stay so.
# The options are explained in docs/klipper-layer.md.
{
  writeTextDir,
  stateDir,
  hostMcuTty,
}:
writeTextDir "printer.cfg" ''
  # Packaged by NixOS from nix/packages/module-config.nix. Edits here don't last.

  # Must stay first: it takes the place of verify_heater, idle_timeout,
  # pid_calibrate and print_stats before Klipper loads its own.
  [kiln]
  contactor_pin: PA1
  heatsink_sensor: temperature_sensor ssr_heatsink
  programs_path: ${stateDir}/programs
  records_path: ${stateDir}/records
  fault_path: ${stateDir}/fault.json

  # Voron Klipper Expander: SSR, contactor, heatsink
  [mcu]
  serial: /dev/serial/by-id/usb-Klipper_stm32f042x6_240005000143534133343520-if00

  # The Pi itself: thermocouple
  [mcu host]
  serial: ${hostMcuTty}

  # Mini12864 adapter: LCD, knob, front button, LEDs, buzzer
  [mcu menu]
  serial: /dev/serial/by-id/usb-Klipper_stm32f042x6_260023001243535031303120-if00

  [printer]
  kinematics: none
  max_velocity: 1
  max_accel: 1

  [heater_generic kiln]
  heater_pin: PA0
  max_power: 1.0
  pwm_cycle_time: 0.3
  sensor_type: KILN_MAX31856
  sensor_pin: host:gpio8
  spi_bus: spidev0.0
  tc_type: K
  tc_use_50Hz_filter: False
  tc_averaging_count: 1
  control: watermark
  max_delta: 0.5
  min_temp: -50
  max_temp: 1300

  [temperature_sensor ssr_heatsink]
  sensor_type: Generic 3950
  sensor_pin: PA6
  pullup_resistor: 4700
  min_temp: -20
  max_temp: 150

  # Klipper shuts down, heat off, if one of these leaves its range.
  [temperature_sensor pi_cpu]
  sensor_type: temperature_host
  min_temp: 0
  max_temp: 90

  [temperature_sensor mcu_expander]
  sensor_type: temperature_mcu
  sensor_mcu: mcu
  min_temp: 0
  max_temp: 100

  [temperature_sensor mcu_menu]
  sensor_type: temperature_mcu
  sensor_mcu: menu
  min_temp: 0
  max_temp: 100

  # The module names the pins of the knob, front button and buzzer itself.
  [kiln_panel]
  spi_bus: spi1
  cs_pin: menu:PA4
  a0_pin: menu:PA2
  rst_pin: menu:PA3
  contrast: 63

  [neopixel fysetc_mini12864]
  pin: menu:PA13
  chain_count: 3
  color_order: RGB
  initial_RED: 0.0
  initial_GREEN: 0.0
  initial_BLUE: 0.0

  # Moonraker and Mainsail report an error without these three.
  [virtual_sdcard]
  path: ${stateDir}/gcodes

  [display_status]

  [pause_resume]
''
