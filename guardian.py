import csv
import os
import time
import subprocess
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import yaml
from netmiko import ConnectHandler

# =========================
# LOAD CONFIGURATION
# =========================

with open("desired_state.yaml", encoding="utf-8") as f:
    policy = yaml.safe_load(f)

with open("inventory.yaml", encoding="utf-8") as f:
    inventory = yaml.safe_load(f)

XYZ = str(policy["npm_xyz"])
SYSLOG = policy["syslog_server"]

LOOPBACK_ID = policy["router_policy"]["loopback_id"]
LOOPBACK_IP = policy["router_policy"]["loopback_ip"]
LOOPBACK_DESC = policy["router_policy"]["loopback_description"]

VLAN_ID = policy["switch_policy"]["vlan_id"]
VLAN_NAME = policy["switch_policy"]["vlan_name"]

POLL_INTERVAL = policy["guardian"]["poll_interval"]
MAX_HEAL_ATTEMPTS = policy["guardian"]["max_heal_attempts"]

PLAYBOOK = "deploy_golden.yaml"
LOG_FILE = f"monitoring_log_{XYZ}.csv"
REPORT_FILE = f"incident_report_{XYZ}.md"

# =========================
# LOAD DEVICES
# =========================

devices = []

for group in inventory["all"]["children"].values():
    for name, data in group["hosts"].items():
        devices.append({
            "name": name,
            "ip": data["ansible_host"],
            "role": "router" if name == "R1" else "switch"
        })

incidents = {}
incident_number = 0
previous_drift = set()

# =========================
# MARKDOWN INCIDENT REPORT
# =========================

def write_report(message):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    new_file = not os.path.exists(REPORT_FILE)

    with open(REPORT_FILE, "a", encoding="utf-8") as f:
        if new_file:
            f.write("# Autonomous Network Guardian\n")
            f.write("## Incident Report - NPM 25782055\n\n")

        f.write(f"- **{timestamp}** — {message}\n")


# =========================
# WEEK 14 - WATCH
# =========================

def check_hostname(prompt, name):
    expected = f"{name}-{XYZ}"
    actual = prompt.strip().replace("#", "").replace(">", "")
    status = "COMPLIANT" if actual == expected else "DRIFT"

    return ("GS-01", "hostname", expected, actual, status)


def check_syslog(output):
    expected = SYSLOG
    actual = output.strip()

    status = (
        "COMPLIANT"
        if expected in actual.split()
        else "DRIFT"
    )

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
        bool(interface.strip())
        and "up" in interface.lower().split()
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

    status = (
        "COMPLIANT"
        if (
            str(VLAN_ID) in actual.split()
            and VLAN_NAME in actual
            and "active" in actual
        )
        else "DRIFT"
    )

    return ("GS-04", "VLAN", expected, actual, status)


def poll_device(device):
    results = []
    conn = None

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
            (device["name"],) + check_hostname(prompt, device["name"])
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

    except Exception as e:
        results.append(
            (
                device["name"],
                "SSH",
                "connectivity",
                "reachable",
                str(e),
                "UNREACHABLE"
            )
        )

    finally:
        if conn:
            conn.disconnect()

    return results


def poll_all():
    all_results = []
    start = time.time()

    with ThreadPoolExecutor(max_workers=7) as executor:
        futures = [
            executor.submit(poll_device, device)
            for device in devices
        ]

        for future in as_completed(futures):
            results = future.result()
            all_results.extend(results)

    return all_results, time.time() - start


# =========================
# OPEN INCIDENT
# =========================

def open_incident(device, drift_rows):
    global incident_number

    if device not in incidents:
        incident_number += 1

        incidents[device] = {
            "number": incident_number,
            "start": time.time(),
            "start_datetime": datetime.now(),
            "attempts": 0,
            "escalated": False
        }

        print(
            f"[INCIDENT] Opened incident "
            f"#{incident_number} for {device}"
        )

        write_report(
            f"### Incident #{incident_number} OPENED — {device}"
        )

        for row in drift_rows:
            if row[0] == device and row[5] == "DRIFT":
                write_report(
                    f"DRIFT detected: {row[2]} | "
                    f"Expected: {row[3]} | Actual: {row[4]}"
                )


# =========================
# WEEK 15 - HEAL
# =========================

def run_ansible(hosts):
    command = [
        "ansible-playbook",
        "-i", "inventory.yaml",
        PLAYBOOK,
        "--limit", ",".join(hosts)
    ]

    print(
        f"[AUTO-HEAL] Running {PLAYBOOK} "
        f"--limit {','.join(hosts)}"
    )

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=300
        )

        print(result.stdout)

        if result.stderr:
            print(result.stderr)

        recap = ""

        if "PLAY RECAP" in result.stdout:
            recap = result.stdout.split("PLAY RECAP")[-1]

        write_report(
            f"Ansible executed for {','.join(hosts)} "
            f"| Exit code: {result.returncode}"
        )

        if recap:
            write_report(f"PLAY RECAP: {recap}")

        return result.returncode

    except subprocess.TimeoutExpired:
        print("[ERROR] Ansible timeout")

        write_report(
            f"Ansible timeout for {','.join(hosts)}"
        )

        return 124

    except Exception as e:
        print(f"[ERROR] Ansible: {e}")

        write_report(
            f"Ansible error: {e}"
        )

        return 1


def heal_drifted(drifted_devices, results):
    for device in drifted_devices:
        open_incident(device, results)

    hosts_to_heal = []

    for device in drifted_devices:
        incident = incidents[device]

        if incident["attempts"] < MAX_HEAL_ATTEMPTS:
            incident["attempts"] += 1
            hosts_to_heal.append(device)

        elif not incident["escalated"]:
            incident["escalated"] = True

            print(
                f"[ESCALATE] {device} - heal limit reached, "
                "waiting for a human"
            )

            write_report(
                f"### ESCALATE — {device} | "
                f"Failed after {MAX_HEAL_ATTEMPTS} attempts"
            )

        else:
            print(
                f"[ESCALATE] {device} - waiting for a human"
            )

    if hosts_to_heal:
        for device in hosts_to_heal:
            incident = incidents[device]

            print(
                f"[AUTO-HEAL] {device} attempt "
                f"{incident['attempts']}/{MAX_HEAL_ATTEMPTS}"
            )

        run_ansible(hosts_to_heal)


# =========================
# VERIFY RECOVERY
# =========================

def verify_recovery(results):
    unreachable = {
        row[0] for row in results
        if row[5] == "UNREACHABLE"
    }

    still_drifted = {
        row[0] for row in results
        if row[5] == "DRIFT"
    }

    for device in list(incidents):
        if (
            device not in still_drifted
            and device not in unreachable
        ):
            incident = incidents[device]

            duration = time.time() - incident["start"]

            print(
                f"[RECOVERED] incident #{incident['number']} "
                f"closed, time to recover {duration:.0f}s"
            )

            write_report(
                f"### RECOVERED — Incident #{incident['number']} "
                f"| Device: {device} "
                f"| Attempts: {incident['attempts']} "
                f"| Time to recover: {duration:.0f}s"
            )

            del incidents[device]


# =========================
# CSV
# =========================

def prepare_csv():
    if not os.path.exists(LOG_FILE):
        with open(LOG_FILE, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)

            writer.writerow([
                "timestamp",
                "cycle",
                "device",
                "code",
                "item",
                "expected",
                "actual",
                "status",
                "action"
            ])


# =========================
# MAIN - WATCH + HEAL
# =========================

def main():
    global previous_drift

    prepare_csv()

    print(
        f"[GUARDIAN - {XYZ}] monitoring "
        + ", ".join(d["name"] for d in devices)
        + f" every {POLL_INTERVAL}s"
    )

    cycle = 0

    try:
        while True:
            cycle += 1

            timestamp = datetime.now().strftime(
                "%Y-%m-%d %H:%M:%S"
            )

            print(f"\n[{timestamp}] === cycle {cycle} ===")

            results, elapsed = poll_all()

            current_drift = {
                (row[0], row[1], row[2])
                for row in results
                if row[5] == "DRIFT"
            }

            drifted_devices = sorted({
                row[0] for row in results
                if row[5] == "DRIFT"
            })

            for row in results:
                device, code, item, expected, actual, status = row

                key = (device, code, item)

                if status == "DRIFT":
                    action = "TRIGGER_ANSIBLE"

                elif key in previous_drift and status == "COMPLIANT":
                    action = "VERIFIED_RECOVERED"

                else:
                    action = "NONE"

                label = (
                    "OK"
                    if status == "COMPLIANT"
                    else status
                )

                print(
                    f"[{label}] {device} {code} {item}: {actual}"
                )

                with open(
                    LOG_FILE, "a", newline="", encoding="utf-8"
                ) as f:
                    writer = csv.writer(f)

                    writer.writerow([
                        timestamp,
                        cycle,
                        device,
                        code,
                        item,
                        expected,
                        actual,
                        status,
                        action
                    ])

            # Heal only DRIFT devices.
            # UNREACHABLE devices are excluded.
            heal_drifted(drifted_devices, results)

            # Verify recovery on the next clean polling cycle.
            verify_recovery(results)

            previous_drift = current_drift

            print(
                f"polled {len(devices)} devices in {elapsed:.2f}s"
            )

            time.sleep(max(0, POLL_INTERVAL - elapsed))

    except KeyboardInterrupt:
        print("\n[GUARDIAN] Watch stopped by user.")

        write_report(
            "Guardian monitoring stopped by user."
        )


if __name__ == "__main__":
    main()
