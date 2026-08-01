# MP4 GB28181 test devices

This deployment uses the open-source `lzh2nix/gb28181Simulator` project at commit
`e2a6097e5af9efcc719a64d1276f6d4551585142`. A local patch adds direct MP4 input,
H.264 AVCC-to-Annex-B conversion, PS/RTP packaging, 90 kHz timestamps, continuous
looping, and WVP-compatible digest registration.

Each MP4 file becomes one independent virtual NVR device with one video channel.
No business data or fake online state is inserted into WVP; the devices must complete
real SIP registration and Catalog exchange before they appear online.

## Start

Run from the prototype directory:

```powershell
.\deploy\gb28181-simulator\start.ps1
```

The default video directory is the project workspace root. Use `-VideoRoot` to
select another directory. Only top-level H.264 MP4 files are used.
Generated device mappings are written to
`server/data/gb28181-simulator-runtime/manifest.json`.

## Stop

```powershell
.\deploy\gb28181-simulator\stop.ps1
```

## Cascade to an upstream platform

WVP-Pro performs the lower-to-upper GB28181 registration and channel sharing. Configure
the upstream platform and share all current MP4 channels with:

```powershell
.\deploy\gb28181-simulator\configure-upstream.ps1 `
  -ServerGBId 44010000002000000001 `
  -ServerIp 192.168.1.50 `
  -ServerPort 5060 `
  -Password '<upstream registration password>'
```

The upstream server must be reachable from this machine. Successful registration,
Catalog delivery, and upstream playback still depend on the upstream platform's actual
SIP/RTP routing and firewall configuration.
