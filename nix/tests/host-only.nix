# Klippy with only the Linux MCU, which it can fully connect to in a VM, and the
# objects kiln-heat-check reads. The two outputs are spare pins of QEMU's own GPIO
# chip, so nothing is attached to them.
{ writeText }:
writeText "host-only.cfg" ''
  [mcu]
  serial: /tmp/klipper_host_mcu
  [printer]
  kinematics: none
  max_velocity: 1
  max_accel: 1
  [heater_generic kiln]
  heater_pin: gpiochip0/gpio0
  sensor_type: temperature_host
  sensor_path: ${writeText "cpu-temperature" "40000\n"}
  control: watermark
  min_temp: 0
  max_temp: 100
  [output_pin contactor_coil]
  pin: gpiochip0/gpio1
  [gcode_macro _KILN_STATE]
  variable_state: 'idle'
  gcode:
''
