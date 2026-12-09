# Monitor sieci to MQTT

Pings your LAN gateway, "the internet" and each WAN path (probes pinned with /32 routes on the router), rates link quality, detects the active link with a short traceroute and runs a full traceroute diagnosis when the connection degrades. Results go to MQTT with Home Assistant auto-discovery (54 entities).

Set the addresses in the options: `gateway`, `wan1_modem`, `wan2_modem`, `target_internet`, `target_wan1`, `target_wan2`.

Full documentation (English and Polish): https://github.com/strzempa/siec2mqtt
