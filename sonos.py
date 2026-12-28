#!/usr/bin/env python3
import os
import sys

import argparse
import multiprocessing
import numpy
import re
import soco
import socket
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ElementTree


def zp_request(zp_ip, request):
    url = 'http://%s:1400/%s' % (zp_ip, request)
    return urllib.request.urlopen(url, timeout=5).read().decode('utf-8')


def name(ip):
    try:
        return socket.gethostbyaddr(ip)[0].split('.')[0]
    except:
        return ip


def fuzz(mac):
    """
    Return a table with the mac address as well as 6 variants. The variants
    are the addresses where each of the last 3 components is offset +/- 1
    address.
    """
    components = [int(x, 16) for x in mac.split(':')]
    offsets = [
        [0, 0, 0,  0,  0, -1], [0, 0, 0, 0, 0, 0], [0, 0, 0, 0, 0, 1],
        [0, 0, 0,  0, -1,  0],                     [0, 0, 0, 0, 1, 0],
        [0, 0, 0, -1,  0,  0],                     [0, 0, 0, 1, 0, 0]
    ]

    table = []
    for variant in offsets:
        table.append(':'.join(['{:02X}'.format(sum(x) % 256)
                               for x in zip(components, variant)]))
    return table


def build_fuzzy_rev_arp():
    """
    Build a reverse arp table to map MAC addresses to host names.

    Many access points have two NICs so the MAC address that the Sonos
    sees may not be the one that shows up in the arp table. Fuzz each
    MAC addr enough so that we have a high likelihood of matching.
    """
    rev_arp_table = {}
    if os.path.exists('/proc/net/arp'):
        for line in open('/proc/net/arp', 'r').read().splitlines():
            fields = line.split()
            if ':' in fields[3]:
                for fuzzy_mac in fuzz(fields[3].upper()):
                    rev_arp_table[fuzzy_mac] = name(fields[0])
    return rev_arp_table


def get_network_data(zp_ip):
    rev_arp = build_fuzzy_rev_arp()

    data = {}
    data['beacons'] = ''
    data['drops'] = ''
    data['prr'] = ''
    data['chsnk_score'] = ''
    data['rssi'] = ''
    data['tx'] = ''

    try:
        response = zp_request(zp_ip, 'status/proc/ath_rincon/station')
        if 'SSID' in response:
            data['ssid'] = list(re.findall(
                r'SSID: \[(.*)\] \((\d+)\) ([0-9A-F:]{17})', response)[0])
            data['channel'] = list(re.findall(
                r'Channel: current: (\d+) ap: (\d+)', response)[0])[1]

            wap_hostname = data['ssid'][2]
            if wap_hostname in rev_arp:
                wap_hostname = rev_arp[wap_hostname]
            data['network'] = wap_hostname

            # Parse the last line of the network receive stats
            tree = ElementTree.fromstring(response)
            cols = re.split(r'\s+', tree[0].text.split("\n")[-3])
            data['beacons'] = cols[5]
            data['drops'] = cols[-3]
            data['prr'] = cols[-4]
        else:
            data['network'] = 'Wired'
            data['channel'] = ''
    except urllib.error.URLError as e:
        # Network errors result in '?' values which should be red flag enough
        pass

    try:
        for line in zp_request(zp_ip, 'status/dmesg').split('\n'):
            match = re.match(r'.* sta RSSI avg=(\d+), TX rate now (\w+).*', line)
            if match:
                (data['rssi'], data['tx']) = match.group(1, 2)
                break
    except urllib.error.URLError as e:
        # Network errors result in '?' values which should be red flag enough
        pass

    try:
        response = zp_request(zp_ip, 'status/perf')
        tree = ElementTree.fromstring(response)
        chsnk = tree.find('./PerformanceCounters/Counter[@name="CHSNK Fill Level"]')

        if chsnk is not None and chsnk.text:
            chsnk_ints = [int(x) for x in chsnk.text.split('\n')[2].split()[1:]][0:11]
            chsnk_sum = numpy.sum(chsnk_ints)
            if chsnk_sum:
                chsnk_score = numpy.dot(chsnk_ints, range(1, 12)) / float(chsnk_sum*11)
                data['chsnk_score'] = '%6.3f' % chsnk_score
    except urllib.error.URLError as e:
        # Network errors result in '?' values which should be red flag enough
        pass

    return data


def get_wifi_scan(zp_ip):
    data = []
    try:
        response = zp_request(zp_ip, 'status/scanresults')
        tree = ElementTree.fromstring(response)
        command = tree.find('./Command')
        if command is not None and command.text:
            for line in command.text.split('\n'):
                if ': chan:' in line:
                    data.append(line)

    except urllib.error.URLError as e:
        # Network errors result in '?' values which should be red flag enough
        pass

    return data


def get_wifi_blacklist(zp_ip):
    data = []
    try:
        response = zp_request(zp_ip, 'status/dmesg')
        tree = ElementTree.fromstring(response)
        command = tree.find('./Command')
        if command is not None and command.text:
            for line in command.text.split('\n'):
                if 'blacklisted' in line:
                    data.append(line)

    except urllib.error.URLError as e:
        # Network errors result in '?' values which should be red flag enough
        pass

    return data


def zp_name(zp):
    return zp.get_speaker_info()['zone_name']


def zp_print(zp, fmt, net_data, level):
    padding = level * '  '

    state = ''
    if zp.is_visible and level == 0:
        try:
            state = zp.get_current_transport_info()['current_transport_state']
        except Exception:
            pass

    # Safely access dictionary values with default empty strings
    network = net_data[zp].get('network', '')
    channel = net_data[zp].get('channel', '')
    rssi = net_data[zp].get('rssi', '')
    beacons = net_data[zp].get('beacons', '')
    drops = net_data[zp].get('drops', '')
    chsnk_score = net_data[zp].get('chsnk_score', '')

    print(fmt % (
        padding + zp_name(zp),
        '%s (%s)' % (network, channel),
        state,
        rssi,
        beacons,
        drops,
        chsnk_score))

    if level == 0:
        for grouped_zp in sorted(zp.group, key=lambda x: zp_name(x)):
            if grouped_zp is not zp:
                zp_print(grouped_zp, fmt, net_data, level + 1)


def all_zps_sorted():
    zps = soco.discover(
        include_invisible=True,
        interface_addr=socket.gethostbyname(socket.gethostname()))
    if zps:
        zps = sorted(zps, key=lambda x: zp_name(x))
    return zps


def map_network(zps, args):
    fmt = '%-18.18s %25.25s %-18.18s  %5.5s %5.5s %5.5s %6.6s'

    # Gather up all net data in parallel. We can't pass ZonePlayer objects
    # across the process boundary so deal in IPs
    net_data = {}
    with multiprocessing.Pool(len(zps)) as p:
        zp_ips = [x.ip_address for x in zps]
        for (zp, nd) in zip(zps, p.map(get_network_data, zp_ips)):
            net_data[zp] = nd

    print(fmt % ('Sonos', 'Network', 'State', 'RSSI', 'B#', 'Drops', 'CHSNK'))
    for zp in zps:
        if zp.is_coordinator:
            zp_print(zp, fmt, net_data, 0)


def wifi_status(zps, args):
    rev_arp = build_fuzzy_rev_arp()

    # Gather up all scan data in parallel. We can't pass ZonePlayer objects
    # across the process boundary so deal in IPs
    scan_data = {}
    zp_ips = [x.ip_address for x in zps]
    with multiprocessing.Pool(len(zps)) as p:
        for (zp, result) in zip(zps, p.map(get_wifi_scan, zp_ips)):
            scan_data[zp] = result

    net_data = {}
    with multiprocessing.Pool(len(zps)) as p:
        for (zp, nd) in zip(zps, p.map(get_network_data, zp_ips)):
            net_data[zp] = nd

    for zp in zps:
        current_ap = net_data[zp]['network']
        print('Sonos: %s (connected to %s)' % (zp_name(zp), current_ap))
        sorted_by_rssi = sorted(
            [x for x in scan_data[zp] if 'rssi: ' in x],
            key=lambda l: int(re.search(r'rssi:\s*(\d+)', l).group(1)),
            reverse=True)
        if sorted_by_rssi:
            filtered = [x for x in sorted_by_rssi if args.filter in x]
            renamed = []

            if filtered:
                for line in filtered:
                    for (mac, name) in rev_arp.items():
                        mac = mac.lower()   # scan results have lower case MAC
                        line = line.replace(mac, '%20.20s' % name)
                    renamed.append(line)
                print('\n'.join(renamed))

                best_ap = re.search(r'(\S+): ', renamed[0]).group(1)
                if current_ap != best_ap:
                    print('******** NOT OPTIMAL: change access point from [%s] to [%s]' % (
                        current_ap, best_ap))

        print('\n')


def wifi_blacklist(zps, args):
    rev_arp = build_fuzzy_rev_arp()

    # Gather up all scan data in parallel. We can't pass ZonePlayer objects
    # across the process boundary so deal in IPs
    scan_data = {}
    zp_ips = [x.ip_address for x in zps]
    with multiprocessing.Pool(len(zps)) as p:
        for (zp, result) in zip(zps, p.map(get_wifi_blacklist, zp_ips)):
            scan_data[zp] = result

    for zp in zps:
        print('Sonos: %s' % zp_name(zp))
        for line in scan_data[zp]:
            for (mac, name) in rev_arp.items():
                mac = mac.lower()   # dmesg results have mac in lower case
                line = line.replace(mac, '%20.20s' % name)
            print(line)
        print()


def reboot_network(zps, args):
    print("REBOOTING THESE SONOS IN 5 SECONDS!\n\t%s\nHit ^C to abort" % \
        "\n\t".join([zp_name(x) for x in zps]))
    time.sleep(5)

    for zp in zps:
        try:
            response = zp_request(zp.ip_address, 'reboot')
            print(response)
        except urllib.error.URLError as e:
            print(e)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Sonos network management and diagnostic tools')
    subparsers = parser.add_subparsers(dest='cmd', help='Command to execute')

    # Make command argument required
    subparsers.required = True

    parser_map = subparsers.add_parser('map', help='Show Sonos network map and diagnostics')
    parser_reboot = subparsers.add_parser('reboot', help='Reboot all Sonos devices')
    parser_wifi_status = subparsers.add_parser('wifi-status', help='Show WiFi status for each Sonos')
    parser_wifi_status.add_argument('--filter', metavar='filter', nargs='?', default='', help='Wifi SSID filter')
    parser_wifi_blacklist = subparsers.add_parser('wifi-blacklist', help='Show WiFi blacklist info')

    args = parser.parse_args()

    zps = all_zps_sorted()
    if not zps:
        print('No Sonos devices detected')
        sys.exit(1)

    cmd_exec = {
        'map': map_network,
        'wifi-status': wifi_status,
        'wifi-blacklist': wifi_blacklist,
        'reboot': reboot_network,
    }

    # Execute the selected command
    cmd_exec[args.cmd](zps, args)


if __name__ == '__main__':
    main(sys.argv)



