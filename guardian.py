import csv
import os
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import yaml
from netmiko import ConnectHandler

with open("desired_state.yaml") as f:
    policy = yaml.safe_load(f)

with open("inventory.yaml") as f:
    inventory = yaml.safe_load(f)

XYZ = policy["npm_xyz"]
SYSLOG = policy["syslog_server"]
LOOPBACK_ID = policy["router_policy"]["loopback_id"]
LOOPBACK_IP = policy["router_policy"]["loopback_ip"]
LOOPBACK_DESC = policy["router_policy"]["loopback_description"]
VLAN_ID = policy["switch_policy"]["vlan_id"]
VLAN_NAME = policy["switch_policy"]["vlan_name"]
POLL_INTERVAL = policy["guardian"]["poll_interval"]

LOG_FILE = f"monitoring_log_{XYZ}.csv"

devices = []

for group in inventory["all"]["children"].values():
    for name, data in group["hosts"].items():
        devices.append({
            "name": name,
            "ip": data["ansible_host"],
            "role": "router" if name == "R1" else "switch"
        })


def check_hostname(prompt, name):
    expected = f"{name}-{XYZ}"
    actual = prompt.strip().replace("#", "").replace(">", "")
    status = "COMPLIANT" if actual == expected else "DRIFT"
    return ("GS-01", "hostname", expected, actual, status)


def check_syslog(output):
    expected = SYSLOG
    actual = output.strip()
    status = "COMPLIANT" if expected in actual.split() else "DRIFT"
    return ("GS-02", "syslog", expected, actual or "missing", status)


def check_loopback(conn):
    config = conn.send_command(
        f"show running-config | section interface Loopback{LOOPBACK_ID}"
    )
    interface = conn.send_command(
        f"show ip interface brief | include Loopback{LOOPBACK_ID}"
    )

    expected = (
        f"Loopback{LOOPBACK_ID}, {LOOPBACK_IP}/32, "
        f"{LOOPBACK_DESC}, up/up"
    )

    checks = [
        f"Loopback{LOOPBACK_ID}" in config,
        LOOPBACK_IP in config,
        LOOPBACK_DESC in config,
        bool(interface.strip()) and "up" in interface.lower().split(),
    ]

    actual = interface.strip() if interface.strip() else "Loopback missing"
    status = "COMPLIANT" if all(checks) else "DRIFT"

    return ("GS-03", "Loopback", expected, actual, status)


def check_vlan(output):
    expected = f"{VLAN_ID} {VLAN_NAME} active"
    actual = "missing"

    for line in output.splitlines():
        if line.strip().startswith(str(VLAN_ID) + " "):
            actual = " ".join(line.split())
            break

    status = "COMPLIANT" if (
        str(VLAN_ID) in actual.split()
        and VLAN_NAME in actual
        and "active" in actual
    ) else "DRIFT"

    return ("GS-04", "VLAN", expected, actual, status)


def poll_device(device):
    results = []
    start = time.time()

    try:
        conn = ConnectHandler(
            device_type="cisco_ios",
            host=device["ip"],
            username="shavina",
            password="1234",
            timeout=10
        )

        prompt = conn.find_prompt()
        results.append(
            (device["name"],) +
            check_hostname(prompt, device["name"])
        )

        syslog = conn.send_command(
            "show running-config | include ^logging host"
        )
        results.append(
            (device["name"],) + check_syslog(syslog)
        )

        if device["role"] == "router":
            results.append(
                (device["name"],) + check_loopback(conn)
            )
        else:
            output = conn.send_command("show vlan brief")
            results.append(
                (device["name"],) + check_vlan(output)
            )

        conn.disconnect()

    except Exception as e:
        results.append(
            (device["name"], "SSH", "reachable", str(e), "UNREACHABLE")
        )

    return results, time.time() - start


def poll_all():
    all_results = []
    start = time.time()

    with ThreadPoolExecutor(max_workers=7) as executor:
        futures = {
            executor.submit(poll_device, device): device
            for device in devices
        }

        for future in as_completed(futures):
            results, _ = future.result()
            all_results.extend(results)

    elapsed = time.time() - start
    return all_results, elapsed


if not os.path.exists(LOG_FILE):
    with open(LOG_FILE, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "timestamp", "cycle", "device", "code",
            "item", "expected", "actual", "status"
        ])


print(
    f"[GUARDIAN - {XYZ}] monitoring "
    + ", ".join(d["name"] for d in devices)
    + f" every {POLL_INTERVAL}s"
)

cycle = 0

try:
    while True:
        cycle += 1
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        print(f"\n[{timestamp}] === cycle {cycle} ===")

        results, elapsed = poll_all()

        with open(LOG_FILE, "a", newline="") as f:
            writer = csv.writer(f)

            for device, code, item, expected, actual, status in results:
                writer.writerow([
                    timestamp, cycle, device, code,
                    item, expected, actual, status
                ])

                label = "OK" if status == "COMPLIANT" else status
                print(f"[{label}] {device} {code} {item}: {actual}")

        print(f"polled {len(devices)} devices in {elapsed:.2f}s")

        time.sleep(max(0, POLL_INTERVAL - elapsed))

except KeyboardInterrupt:
    print("\n[GUARDIAN] Watch stopped by user.")
