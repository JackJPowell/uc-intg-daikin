# Daikin integration changelog

## v0.5.0

- Shorten OneCTA unit entity IDs to leave room for the Remote's namespace in sensor widgets. Add setup migration from versions 0.4.1 and earlier to replace legacy OneCTA entity references with the hashed IDs in activities and pages. Configure the new entities before running migration; local entity IDs are unchanged.
- Add an Adaptive cloud polling option: every 5 minutes when any unit is on, or 30 minutes when all units are off. Power commands reschedule the next poll without an immediate cloud refresh.

## v0.4.1

- Updates Setup Flow

## v0.4.0

- Add Conservative (15 min), Balanced (10 min), and Aggressive (8 min) cloud polling profiles in setup and account updates. Existing accounts default to 15 minutes.
- Refresh cached local controller data at the configured polling interval even without entity subscriptions.
- Add a read-only Set temperature sensor for local and OneCTA units.

## v0.3.0 - 12-28-2026

- Add Temperature + and Temperature − buttons that adjust the active setpoint by the unit's reported step, falling back to 0.5 °C or 1 °F.

## v0.2.4 - 12-20-2026

- Correct release version metadata to consistently use 0.2.4.

## v0.2.3 - 12-20-2026

- Use ucapi-framework 1.13.0 and its helper for safely applying renewed OneCTA authorization.
- Show specific instructions when renewed authorization uses the wrong OneCTA account.

## v0.2.2 - 12-16-2026

- Choose a local connection or connect through the OneCTA cloud.
- Sign in with Daikin to control compatible cloud-connected air conditioners.
- Use a username and password when required for a local connection.

## v0.1.0 - 12-11-2026

- Control your Daikin air conditioner directly from your remote.
- Easily find your air conditioner on your network or enter its address.
- Adjust temperature, operating mode, fan speed, swing, and presets.
- View temperature, humidity, and energy use.
- Control individual zones, air purification, and power limits on supported models.
