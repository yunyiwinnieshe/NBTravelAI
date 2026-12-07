#!/bin/zsh

if [[ ! -t 0 ]]; then
  echo "Run this script in Terminal to enter your keys privately."
  exit 1
fi

account=$(/usr/bin/id -un) || exit 1

echo "Enter your Duffel test token when Keychain asks for a password."
echo "Paste only the token, without Bearer."
/usr/bin/security add-generic-password -U -a "$account" \
  -s dev.travelai.waypoint.duffel-test -w || exit 1

echo "Enter your DeepSeek API key when Keychain asks for a password."
/usr/bin/security add-generic-password -U -a "$account" \
  -s dev.travelai.waypoint.deepseek -w || exit 1

echo "Keys saved in Keychain. Run ./start-demo.command to start Waypoint."
