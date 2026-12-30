from collections import Counter
from dataclasses import dataclass, field
import datetime
import io
import os
import re
import time
from typing import Any

import numpy as np
import openpyxl
from openpyxl.styles import Font
import pandas as pd
from google.adk.tools import ToolContext
from google.cloud import migrationcenter_v1
from google.genai import types

from .app_utils.drive_utils import (
    is_auto_drive_upload_enabled,
    try_upload_to_google_drive,
)
from .app_utils.gcs_utils import get_bucket_name, write_gcs_bytes
from .app_utils.project_utils import get_project_id
from .data_prep import DISK_INFO_REQUIRED_COLUMNS, validate_and_prepare_disk_info

VM_INFO_COLUMNS = [
    "MachineId",
    "MachineName",
    "PrimaryIPAddress(optional)",
    "PrimaryMACAddress(optional)",
    "PublicIPAddress(optional)",
    "IpAddressListSemiColonDelimited(optional)",
    "TotalDiskAllocatedGiB",
    "TotalDiskUsedGiB",
    "MachineTypeLabel(optional)",
    "AllocatedProcessorCoreCount",
    "MemoryGiB",
    "HostingLocation(optional)",
    "OsType(optional)",
    "OsPublisher(optional)",
    "OsName",
    "OsVersion(optional)",
    "MachineStatus(optional)",
    "ProvisioningState(optional)",
    "CreateDate(optional)",
    "IsPhysical",
]

TAG_INFO_COLUMNS = ["MachineId", "Key", "Value"]

PERF_INFO_COLUMNS = [
    "MachineId",
    "TimeStamp",
    "CpuUtilizationPercentage",
    "MemoryUtilizationPercentage(optional)",
    "AvailableMemoryBytes",
    "DiskReadOperationsPerSec",
    "DiskWriteOperationsPerSec",
    "NetworkBytesPerSecSent",
    "NetworkBytesPerSecReceived",
]

RVTOOLS_SHEETS = [
    "vInfo",
    "vDisk",
    "vPartition",
    "vCPU",
    "vMemory",
    "vNetwork",
    "vHost",
]

RVTOOLS_VINFO_HEADERS = [
    "VM",
    "Powerstate",
    "Template",
    "Config status",
    "DNS Name",
    "Connection state",
    "Guest state",
    "CPUs",
    "Memory",
    "Active Memory",
    "NICs",
    "Disks",
    "Total disk capacity MiB",
    "Provisioned MiB",
    "In Use MiB",
    "Primary IP Address",
    "Network #1",
    "Datacenter",
    "Cluster",
    "Host",
    "Folder",
    "OS according to the configuration file",
    "OS according to the VMware Tools",
    "VM ID",
    "VM UUID",
    "VI SDK Server",
    "VI SDK API Version",
]

RVTOOLS_VDISK_HEADERS = [
    "VM",
    "Powerstate",
    "Disk",
    "Disk Key",
    "Capacity MiB",
    "Disk Mode",
    "Thin",
    "Controller",
    "Disk Path",
    "Raw Comp. Mode",
    "Datacenter",
    "Cluster",
    "Host",
    "OS according to the configuration file",
    "OS according to the VMware Tools",
    "VM ID",
    "VM UUID",
    "VI SDK Server",
]

RVTOOLS_VPARTITION_HEADERS = [
    "VM",
    "Powerstate",
    "Disk Key",
    "Disk",
    "Capacity MiB",
    "Consumed MiB",
    "Free MiB",
    "Free %",
    "OS according to the configuration file",
    "OS according to the VMware Tools",
    "VM ID",
    "VM UUID",
    "VI SDK Server",
]

RVTOOLS_VCPU_HEADERS = [
    "VM",
    "Powerstate",
    "CPUs",
    "Sockets",
    "Cores p/s",
    "Cluster",
    "Host",
    "OS according to the configuration file",
    "OS according to the VMware Tools",
    "VM ID",
    "VM UUID",
    "VI SDK Server",
]

RVTOOLS_VMEMORY_HEADERS = [
    "VM",
    "Powerstate",
    "Size MiB",
    "Consumed",
    "Cluster",
    "Host",
    "OS according to the configuration file",
    "VM ID",
    "VM UUID",
    "VI SDK Server",
]

RVTOOLS_VNETWORK_HEADERS = [
    "VM",
    "Powerstate",
    "NIC label",
    "Adapter",
    "Network",
    "Mac Address",
    "IPv4 Address",
    "IPv6 Address",
    "Cluster",
    "OS according to the configuration file",
    "OS according to the VMware Tools",
    "VM ID",
    "VM UUID",
    "VI SDK Server",
]

RVTOOLS_VHOST_HEADERS = [
    "Host",
    "Datacenter",
    "Cluster",
    "Config status",
    "CPU Model",
    "Speed",
    "HT Available",
    "HT Active",
    "# CPU",
    "Cores per CPU",
    "# Cores",
    "CPU usage %",
    "# Memory",
    "Memory usage %",
    "# NICs",
    "# HBAs",
    "# VMs total",
    "# VMs",
    "VMs per Core",
    "# vCPUs",
    "vCPUs per Core",
    "vRAM",
    "ESX Version",
    "Boot time",
    "Vendor",
    "Model",
    "NTP Server(s)",
    "Time Zone",
]


@dataclass
class VMRecord:
    asset_id: str
    machine_id: str
    machine_name: str
    uuid: str
    vm_id: str
    power_state_mc: str
    power_state_rvtools: str
    guest_state_rvtools: str
    cores: int
    sockets: int
    cores_per_socket: int
    memory_mib: int
    memory_gib: float
    active_memory_mib: int
    total_disk_allocated_gib: float
    total_disk_used_gib: float
    total_disk_allocated_mib: int
    total_disk_used_mib: int
    os_name: str
    os_family: str  # "Linux", "Windows", or "Other"
    os_type_mc: str  # "Linux" or "Windows"
    os_version: str
    os_publisher: str
    primary_ip: str
    public_ip: str
    primary_mac: str
    ip_list: list[str] = field(default_factory=list)
    nics: list[dict[str, Any]] = field(default_factory=list)
    disks: list[dict[str, Any]] = field(default_factory=list)
    datacenter: str = "Datacenter-01"
    cluster: str = "Default-Cluster"
    host: str = "esx-01.local"
    folder: str = "/Datacenter-01/vm"
    vcenter_server: str = "vcenter.local"
    vcenter_version: str = "8.0.3.0"
    esx_version: str = "VMware ESXi 8.0.2"
    machine_type_label: str = "VMware VM"
    provisioning_state: str = ""
    create_date: str = ""
    is_physical: bool = False
    labels: dict[str, str] = field(default_factory=dict)
    groups: list[str] = field(default_factory=list)
    perf_samples: list[dict[str, Any]] = field(default_factory=list)


def _sanitize_machine_id(raw_id: str, fallback_idx: int = 1) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "-", str(raw_id or "").strip())
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")
    return cleaned if cleaned else f"vm-{fallback_idx}"


def _classify_os_family(os_name: str, family_enum_str: str = "") -> str:
    combined = f"{os_name} {family_enum_str}".lower()
    if "windows" in combined or "win" in family_enum_str.lower():
        return "Windows"
    if any(
        k in combined
        for k in [
            "linux",
            "ubuntu",
            "rhel",
            "red hat",
            "centos",
            "debian",
            "suse",
            "sles",
            "photon",
            "oracle",
            "rocky",
            "alma",
            "fedora",
            "unix",
            "freebsd",
            "solaris",
            "aix",
        ]
    ):
        return "Linux"
    return "Other"


def _map_power_states(raw_state: str) -> tuple[str, str, str]:
    """Returns (mc_status, rvtools_powerstate, rvtools_guest_state)."""
    s = str(raw_state or "").strip().lower().replace("power_state_", "")
    if s in (
        "active",
        "on",
        "poweredon",
        "powered on",
        "running",
        "vm running",
        "1",
    ):
        return "running", "poweredOn", "running"
    if "suspend" in s:
        return "suspended", "suspended", "notRunning"
    if s in (
        "off",
        "poweredoff",
        "powered off",
        "stopped",
        "user stopped",
        "deallocated",
        "vm deallocated",
    ):
        return "user stopped", "poweredOff", "notRunning"
    return "running", "poweredOn", "running"


def _asset_to_vm_record(asset: Any, idx: int) -> VMRecord:
    asset_name = getattr(asset, "name", "") or f"assets/vm-{idx}"
    asset_id = asset_name.split("/")[-1]
    md = getattr(asset, "machine_details", None)
    vm_details = getattr(asset, "virtual_machine_details", None)

    raw_uuid = asset_id
    machine_name = asset_id
    cores = 2
    sockets = 1
    memory_mib = 4096
    raw_power = "ACTIVE"
    os_name = "Linux"
    os_version = ""
    family_str = ""
    primary_ip = ""
    public_ip = ""
    primary_mac = ""
    ip_list: list[str] = []
    nics: list[dict[str, Any]] = []
    disks: list[dict[str, Any]] = []
    total_cap_bytes = 0
    total_free_bytes = 0
    cluster = "Default-Cluster"
    datacenter = "Datacenter-01"
    host = f"esx-0{(idx % 4) + 1}.local"
    folder = "/Datacenter-01/vm"
    vcenter_server = "vcenter.local"
    vcenter_version = "8.0.3.0"
    esx_version = "VMware ESXi 8.0.2"
    vm_id = f"vm-{1000 + idx}"
    machine_type_label = "VMware VM"
    provisioning_state = ""
    create_date = ""
    is_physical = False

    if md:
        if getattr(md, "uuid", None):
            raw_uuid = str(md.uuid).strip()
        if getattr(md, "machine_name", None):
            machine_name = str(md.machine_name).strip()
        cores = int(getattr(md, "core_count", 0) or 0)
        memory_mib = int(getattr(md, "memory_mb", 0) or 0)

        arch = getattr(md, "architecture", None)
        if arch and getattr(arch, "cpu_socket_count", 0):
            sockets = max(1, int(arch.cpu_socket_count))
        elif cores >= 4 and cores % 2 == 0:
            sockets = 2

        p_state = getattr(md, "power_state", None)
        raw_power = (
            p_state.name if hasattr(p_state, "name") else str(p_state or "ACTIVE")
        )

        ct = getattr(md, "create_time", None) or getattr(asset, "create_time", None)
        if ct and getattr(ct, "seconds", 0):
            dt = datetime.datetime.fromtimestamp(
                int(ct.seconds), tz=datetime.timezone.utc
            )
            create_date = dt.strftime("%Y-%m-%d %H:%M:%S+00:00")

        guest_os = getattr(md, "guest_os", None)
        if guest_os:
            if getattr(guest_os, "os_name", None):
                os_name = str(guest_os.os_name).strip()
            if getattr(guest_os, "version", None):
                os_version = str(guest_os.version).strip()
            fam_enum = getattr(guest_os, "family", None)
            family_str = (
                fam_enum.name
                if hasattr(fam_enum, "name")
                else str(fam_enum or "")
            )

        net = getattr(md, "network", None)
        if net:
            primary_ip = str(getattr(net, "primary_ip_address", "") or "").strip()
            public_ip = str(getattr(net, "public_ip_address", "") or "").strip()
            primary_mac = str(getattr(net, "primary_mac_address", "") or "").strip()
            adapters = getattr(net, "adapters", None)
            adapter_entries = getattr(adapters, "entries", []) if adapters else []
            for a_idx, adapter in enumerate(adapter_entries):
                mac = (
                    str(getattr(adapter, "mac_address", "") or "").strip()
                    or primary_mac
                    or f"00:50:56:00:{(idx >> 8) & 0xFF:02x}:{idx & 0xFF:02x}"
                )
                adapter_type = (
                    str(getattr(adapter, "adapter_type", "") or "").strip()
                    or "Vmxnet3"
                )
                addr_list_obj = getattr(adapter, "addresses", None)
                addr_entries = (
                    getattr(addr_list_obj, "entries", []) if addr_list_obj else []
                )
                ipv4 = ""
                for addr in addr_entries:
                    ip_val = str(getattr(addr, "ip_address", "") or "").strip()
                    if ip_val:
                        if ip_val not in ip_list:
                            ip_list.append(ip_val)
                        if not ipv4:
                            ipv4 = ip_val
                if not ipv4 and a_idx == 0 and primary_ip:
                    ipv4 = primary_ip
                nics.append(
                    {
                        "label": f"Network adapter {a_idx + 1}",
                        "adapter": adapter_type,
                        "network": "VM Network",
                        "mac": mac,
                        "ipv4": ipv4,
                        "ipv6": None,
                    }
                )
            if primary_ip and primary_ip not in ip_list:
                ip_list.insert(0, primary_ip)
            if public_ip and public_ip not in ip_list:
                ip_list.append(public_ip)

        disks_obj = getattr(md, "disks", None)
        if disks_obj:
            total_cap_bytes = int(getattr(disks_obj, "total_capacity_bytes", 0) or 0)
            total_free_bytes = int(getattr(disks_obj, "total_free_bytes", 0) or 0)
            disk_list_obj = getattr(disks_obj, "disks", None)
            disk_entries = (
                getattr(disk_list_obj, "entries", []) if disk_list_obj else []
            )
            for d_idx, d_entry in enumerate(disk_entries):
                c_bytes = int(getattr(d_entry, "capacity_bytes", 0) or 0)
                f_bytes = int(getattr(d_entry, "free_bytes", 0) or 0)
                u_bytes = max(0, c_bytes - f_bytes) if f_bytes > 0 else 0
                c_gib = round(c_bytes / (1024.0**3), 2)
                u_gib = min(c_gib, round(u_bytes / (1024.0**3), 2))
                c_mib = int(round(c_bytes / (1024.0**2)))
                u_mib = min(c_mib, int(round(u_bytes / (1024.0**2))))
                free_mib = max(0, c_mib - u_mib)

                raw_label = str(getattr(d_entry, "disk_label", "") or "").strip()
                disk_label = raw_label or f"Hard disk {d_idx + 1}"
                storage_type = (
                    str(getattr(d_entry, "disk_label_type", "") or "").strip()
                    or "Standard"
                )

                vmw_cfg = getattr(d_entry, "vmware", None)
                thin_str = "True"
                if vmw_cfg and hasattr(vmw_cfg, "thin_provisioned"):
                    thin_str = "True" if vmw_cfg.thin_provisioned else "False"

                part_obj = getattr(d_entry, "partitions", None)
                part_entries = getattr(part_obj, "entries", []) if part_obj else []
                mount_point = ""
                if part_entries:
                    mount_point = str(
                        getattr(part_entries[0], "mount_point", "") or ""
                    ).strip()

                disks.append(
                    {
                        "disk_label": disk_label,
                        "rvtools_disk_name": (
                            disk_label
                            if disk_label.lower().startswith("hard disk")
                            else f"Hard disk {d_idx + 1}"
                        ),
                        "disk_key": 2000 + d_idx,
                        "size_gib": c_gib,
                        "used_gib": u_gib,
                        "size_mib": c_mib,
                        "used_mib": u_mib,
                        "free_mib": free_mib,
                        "storage_type": storage_type,
                        "thin": thin_str,
                        "disk_mode": "persistent",
                        "controller": "VMware paravirtual SCSI",
                        "disk_path": f"[Datastore_1] {machine_name}/{machine_name}_{d_idx + 1}.vmdk",
                        "mount_point": mount_point,
                    }
                )

        platform = getattr(md, "platform", None)
        if platform:
            gen_det = getattr(platform, "generic_details", None)
            vmw_det = getattr(platform, "vmware_details", None)
            aws_det = getattr(platform, "aws_ec2_details", None)
            az_det = getattr(platform, "azure_vm_details", None)
            phys_det = getattr(platform, "physical_details", None)

            if gen_det and getattr(gen_det, "location", None):
                cluster = str(gen_det.location).strip()
            if vmw_det:
                if getattr(vmw_det, "vcenter_folder", None):
                    folder = str(vmw_det.vcenter_folder).strip()
                if getattr(vmw_det, "vcenter_uri", None):
                    vcenter_server = str(vmw_det.vcenter_uri).strip()
                if getattr(vmw_det, "vcenter_version", None):
                    vcenter_version = str(vmw_det.vcenter_version).strip()
                if getattr(vmw_det, "esx_version", None):
                    esx_version = str(vmw_det.esx_version).strip()
                if getattr(vmw_det, "vcenter_vm_id", None):
                    vm_id = str(vmw_det.vcenter_vm_id).strip()
            if aws_det:
                if getattr(aws_det, "machine_type_label", None):
                    machine_type_label = str(aws_det.machine_type_label).strip()
                if getattr(aws_det, "location", None):
                    cluster = str(aws_det.location).strip()
            if az_det:
                if getattr(az_det, "machine_type_label", None):
                    machine_type_label = str(az_det.machine_type_label).strip()
                if getattr(az_det, "location", None):
                    cluster = str(az_det.location).strip()
                if getattr(az_det, "provisioning_state", None):
                    provisioning_state = str(az_det.provisioning_state).strip()
            if phys_det and hasattr(platform, "_pb"):
                if platform._pb.WhichOneof("vendor_details") == "physical_details":
                    is_physical = True
                    if getattr(phys_det, "location", None):
                        cluster = str(phys_det.location).strip()

    elif vm_details:
        if getattr(vm_details, "vm_name", None):
            machine_name = str(vm_details.vm_name).strip()
        if getattr(vm_details, "bios_uuid", None):
            raw_uuid = str(vm_details.bios_uuid).strip()
        cores = int(getattr(vm_details, "core_count", 0) or 0)
        memory_mib = int(getattr(vm_details, "memory_mb", 0) or 0)
        os_name = str(getattr(vm_details, "guest_os", "") or "Linux").strip()

    os_family = _classify_os_family(os_name, family_str)
    os_type_mc = "Windows" if os_family == "Windows" else "Linux"
    mc_status, rv_power, rv_guest = _map_power_states(raw_power)

    # Calculate totals from disks if total_cap_bytes is 0
    if total_cap_bytes <= 0 and disks:
        total_alloc_gib = round(sum(d["size_gib"] for d in disks), 2)
        total_used_gib = round(sum(d["used_gib"] for d in disks), 2)
        total_alloc_mib = sum(d["size_mib"] for d in disks)
        total_used_mib = sum(d["used_mib"] for d in disks)
    else:
        total_alloc_gib = round(total_cap_bytes / (1024.0**3), 2)
        used_bytes = (
            max(0, total_cap_bytes - total_free_bytes) if total_free_bytes > 0 else 0
        )
        total_used_gib = min(total_alloc_gib, round(used_bytes / (1024.0**3), 2))
        total_alloc_mib = int(round(total_cap_bytes / (1024.0**2)))
        total_used_mib = min(total_alloc_mib, int(round(used_bytes / (1024.0**2))))

    if not disks:
        disks.append(
            {
                "disk_label": "Hard disk 1",
                "rvtools_disk_name": "Hard disk 1",
                "disk_key": 2000,
                "size_gib": total_alloc_gib,
                "used_gib": total_used_gib,
                "size_mib": total_alloc_mib,
                "used_mib": total_used_mib,
                "free_mib": max(0, total_alloc_mib - total_used_mib),
                "storage_type": "Standard",
                "thin": "True",
                "disk_mode": "persistent",
                "controller": "VMware paravirtual SCSI",
                "disk_path": f"[Datastore_1] {machine_name}/{machine_name}_1.vmdk",
                "mount_point": "C:\\" if os_family == "Windows" else "/",
            }
        )
    else:
        for d in disks:
            if not d.get("mount_point"):
                d["mount_point"] = "C:\\" if os_family == "Windows" else "/"

    if not nics:
        default_mac = (
            primary_mac
            or f"00:50:56:00:{(idx >> 8) & 0xFF:02x}:{idx & 0xFF:02x}"
        )
        nics.append(
            {
                "label": "Network adapter 1",
                "adapter": "Vmxnet3",
                "network": "VM Network",
                "mac": default_mac,
                "ipv4": primary_ip or "",
                "ipv6": None,
            }
        )

    labels_dict: dict[str, str] = {}
    if getattr(asset, "labels", None):
        for k, v in asset.labels.items():
            labels_dict[str(k)] = str(v)

    assigned_groups: list[str] = []
    if getattr(asset, "assigned_groups", None):
        for g in asset.assigned_groups:
            assigned_groups.append(str(g).split("/")[-1])

    # Extract performance samples if available
    perf_samples: list[dict[str, Any]] = []
    perf_data = getattr(asset, "performance_data", None)
    if perf_data and getattr(perf_data, "daily_resource_usage_aggregations", None):
        for agg in perf_data.daily_resource_usage_aggregations:
            d_obj = getattr(agg, "date", None)
            if d_obj and getattr(d_obj, "year", 0):
                ts = f"{int(d_obj.year):04d}-{int(d_obj.month or 1):02d}-{int(d_obj.day or 1):02d} 00:00:00+00:00"
            else:
                ts = "2026-01-01 00:00:00+00:00"
            cpu_obj = getattr(agg, "cpu", None)
            mem_obj = getattr(agg, "memory", None)
            net_obj = getattr(agg, "network", None)
            disk_obj = getattr(agg, "disk", None)

            cpu_pct = round(
                float(getattr(getattr(cpu_obj, "utilization_percentage", None), "mean", 0.0) or 0.0),
                2,
            )
            mem_pct = round(
                float(getattr(getattr(mem_obj, "utilization_percentage", None), "mean", 0.0) or 0.0),
                2,
            )
            avail_bytes = int(
                max(0.0, memory_mib * (1024.0**2) * (1.0 - mem_pct / 100.0))
            )
            iops = round(
                float(getattr(getattr(disk_obj, "iops", None), "mean", 0.0) or 0.0),
                2,
            )
            in_bps = round(
                float(getattr(getattr(net_obj, "ingress_bps", None), "mean", 0.0) or 0.0),
                2,
            )
            out_bps = round(
                float(getattr(getattr(net_obj, "egress_bps", None), "mean", 0.0) or 0.0),
                2,
            )
            perf_samples.append(
                {
                    "timestamp": ts,
                    "cpu_pct": cpu_pct,
                    "mem_pct": mem_pct,
                    "avail_mem_bytes": avail_bytes,
                    "disk_read_iops": round(iops / 2.0, 2),
                    "disk_write_iops": round(iops / 2.0, 2),
                    "net_sent_bps": out_bps,
                    "net_recv_bps": in_bps,
                }
            )

    machine_id = _sanitize_machine_id(raw_uuid or asset_id, idx)
    mem_gib = round(memory_mib / 1024.0, 2)
    active_mem_mib = int(round(memory_mib * 0.7)) if memory_mib > 0 else 0
    cores_per_socket = max(1, cores // max(1, sockets))

    return VMRecord(
        asset_id=asset_id,
        machine_id=machine_id,
        machine_name=machine_name,
        uuid=raw_uuid,
        vm_id=vm_id,
        power_state_mc=mc_status,
        power_state_rvtools=rv_power,
        guest_state_rvtools=rv_guest,
        cores=cores,
        sockets=sockets,
        cores_per_socket=cores_per_socket,
        memory_mib=memory_mib,
        memory_gib=mem_gib,
        active_memory_mib=active_mem_mib,
        total_disk_allocated_gib=total_alloc_gib,
        total_disk_used_gib=total_used_gib,
        total_disk_allocated_mib=total_alloc_mib,
        total_disk_used_mib=total_used_mib,
        os_name=os_name,
        os_family=os_family,
        os_type_mc=os_type_mc,
        os_version=os_version,
        os_publisher="",
        primary_ip=primary_ip,
        public_ip=public_ip,
        primary_mac=primary_mac,
        ip_list=ip_list,
        nics=nics,
        disks=disks,
        datacenter=datacenter,
        cluster=cluster,
        host=host,
        folder=folder,
        vcenter_server=vcenter_server,
        vcenter_version=vcenter_version,
        esx_version=esx_version,
        machine_type_label=machine_type_label,
        provisioning_state=provisioning_state,
        create_date=create_date,
        is_physical=is_physical,
        labels=labels_dict,
        groups=assigned_groups,
        perf_samples=perf_samples,
    )


async def _load_records_from_session_artifacts(
    tool_context: ToolContext | None,
) -> list[VMRecord]:
    """Fallback loader that converts session-staged vmInfo.csv, diskInfo.csv, and staged_labels.csv into VMRecords."""
    if not tool_context:
        return []
    try:
        vm_part = await tool_context.load_artifact("vmInfo.csv")
        if not vm_part:
            return []
        vm_text = vm_part.text or (
            vm_part.inline_data.data.decode("utf-8") if vm_part.inline_data else ""
        )
        if not vm_text:
            return []
        df_vms = pd.read_csv(io.StringIO(vm_text))
    except Exception:
        return []

    df_disks = pd.DataFrame()
    try:
        disk_part = await tool_context.load_artifact("diskInfo.csv")
        if disk_part:
            disk_text = disk_part.text or (
                disk_part.inline_data.data.decode("utf-8")
                if disk_part.inline_data
                else ""
            )
            if disk_text:
                df_disks = pd.read_csv(io.StringIO(disk_text))
    except Exception:
        pass

    df_tags = pd.DataFrame()
    try:
        tag_part = await tool_context.load_artifact("staged_labels.csv")
        if tag_part:
            tag_text = tag_part.text or (
                tag_part.inline_data.data.decode("utf-8")
                if tag_part.inline_data
                else ""
            )
            if tag_text:
                df_tags = pd.read_csv(io.StringIO(tag_text))
    except Exception:
        pass

    records: list[VMRecord] = []
    for idx, row in df_vms.iterrows():
        row_num = int(idx) + 1
        raw_mid = str(row.get("MachineId", f"vm-{row_num}")).strip()
        mid = _sanitize_machine_id(raw_mid, row_num)
        mname = str(row.get("MachineName", mid)).strip()
        cores = int(float(row.get("AllocatedProcessorCoreCount", 2) or 2))
        mem_gib = float(row.get("MemoryGiB", 4.0) or 4.0)
        mem_mib = int(round(mem_gib * 1024))
        alloc_gib = float(row.get("TotalDiskAllocatedGiB", 0.0) or 0.0)
        used_gib = min(alloc_gib, float(row.get("TotalDiskUsedGiB", 0.0) or 0.0))
        alloc_mib = int(round(alloc_gib * 1024))
        used_mib = min(alloc_mib, int(round(used_gib * 1024)))
        os_name = str(row.get("OsName", "Linux") or "Linux").strip()
        os_type_hint = str(row.get("OsType(optional)", "") or "").strip()
        os_family = _classify_os_family(os_name, os_type_hint)
        os_type_mc = "Windows" if os_family == "Windows" else "Linux"
        raw_status = str(row.get("MachineStatus(optional)", "running") or "running")
        mc_status, rv_power, rv_guest = _map_power_states(raw_status)
        primary_ip = str(row.get("PrimaryIPAddress(optional)", "") or "").strip()
        if primary_ip == "nan":
            primary_ip = ""

        vm_disks: list[dict[str, Any]] = []
        if not df_disks.empty and "MachineId" in df_disks.columns:
            matched_disks = df_disks[
                df_disks["MachineId"].astype(str).str.strip() == raw_mid
            ]
            for d_idx, d_row in enumerate(matched_disks.to_dict("records")):
                s_gib = float(d_row.get("SizeInGib", 0.0) or 0.0)
                u_gib = min(s_gib, float(d_row.get("UsedInGib", 0.0) or 0.0))
                s_mib = int(round(s_gib * 1024))
                u_mib = min(s_mib, int(round(u_gib * 1024)))
                d_label = str(
                    d_row.get("DiskLabel", f"Hard disk {d_idx + 1}")
                ).strip()
                vm_disks.append(
                    {
                        "disk_label": d_label,
                        "rvtools_disk_name": (
                            d_label
                            if d_label.lower().startswith("hard disk")
                            else f"Hard disk {d_idx + 1}"
                        ),
                        "disk_key": 2000 + d_idx,
                        "size_gib": round(s_gib, 2),
                        "used_gib": round(u_gib, 2),
                        "size_mib": s_mib,
                        "used_mib": u_mib,
                        "free_mib": max(0, s_mib - u_mib),
                        "storage_type": str(
                            d_row.get("StorageTypeLabel", "Standard") or "Standard"
                        ),
                        "thin": "True",
                        "disk_mode": "persistent",
                        "controller": "VMware paravirtual SCSI",
                        "disk_path": f"[Datastore_1] {mname}/{mname}_{d_idx + 1}.vmdk",
                        "mount_point": "C:\\" if os_family == "Windows" else "/",
                    }
                )
        if not vm_disks:
            vm_disks.append(
                {
                    "disk_label": "Hard disk 1",
                    "rvtools_disk_name": "Hard disk 1",
                    "disk_key": 2000,
                    "size_gib": round(alloc_gib, 2),
                    "used_gib": round(used_gib, 2),
                    "size_mib": alloc_mib,
                    "used_mib": used_mib,
                    "free_mib": max(0, alloc_mib - used_mib),
                    "storage_type": "Standard",
                    "thin": "True",
                    "disk_mode": "persistent",
                    "controller": "VMware paravirtual SCSI",
                    "disk_path": f"[Datastore_1] {mname}/{mname}_1.vmdk",
                    "mount_point": "C:\\" if os_family == "Windows" else "/",
                }
            )

        labels_dict: dict[str, str] = {}
        if not df_tags.empty and "MachineId" in df_tags.columns:
            matched_tags = df_tags[
                df_tags["MachineId"].astype(str).str.strip() == raw_mid
            ]
            for t_row in matched_tags.to_dict("records"):
                labels_dict[str(t_row.get("Key", "tag")).strip()] = str(
                    t_row.get("Value", "")
                ).strip()

        sockets = 2 if (cores >= 4 and cores % 2 == 0) else 1
        records.append(
            VMRecord(
                asset_id=mid,
                machine_id=mid,
                machine_name=mname,
                uuid=mid,
                vm_id=f"vm-{1000 + row_num}",
                power_state_mc=mc_status,
                power_state_rvtools=rv_power,
                guest_state_rvtools=rv_guest,
                cores=cores,
                sockets=sockets,
                cores_per_socket=max(1, cores // sockets),
                memory_mib=mem_mib,
                memory_gib=round(mem_gib, 2),
                active_memory_mib=int(round(mem_mib * 0.7)),
                total_disk_allocated_gib=round(alloc_gib, 2),
                total_disk_used_gib=round(used_gib, 2),
                total_disk_allocated_mib=alloc_mib,
                total_disk_used_mib=used_mib,
                os_name=os_name,
                os_family=os_family,
                os_type_mc=os_type_mc,
                os_version="",
                os_publisher="",
                primary_ip=primary_ip,
                public_ip="",
                primary_mac=f"00:50:56:00:{(row_num >> 8) & 0xFF:02x}:{row_num & 0xFF:02x}",
                ip_list=[primary_ip] if primary_ip else [],
                nics=[
                    {
                        "label": "Network adapter 1",
                        "adapter": "Vmxnet3",
                        "network": "VM Network",
                        "mac": f"00:50:56:00:{(row_num >> 8) & 0xFF:02x}:{row_num & 0xFF:02x}",
                        "ipv4": primary_ip,
                        "ipv6": None,
                    }
                ],
                disks=vm_disks,
                labels=labels_dict,
            )
        )
    return records


async def fetch_vm_records(
    group_id: str | None = None,
    tool_context: ToolContext | None = None,
) -> tuple[list[VMRecord], str, str, str]:
    """Fetches VMRecords from Migration Center (filtered by group_id if specified), with fallback to session artifacts.

    Returns:
        Tuple of (records, project_id, location, resolved_scope_label)
    """
    project_id = get_project_id() or "unknown-project"
    location = (
        os.environ.get("GCP_LOCATION")
        or os.environ.get("GOOGLE_CLOUD_LOCATION")
        or "us-central1"
    )
    if location == "global":
        location = "us-central1"

    parent = f"projects/{project_id}/locations/{location}"
    scope_label = "All Servers"
    target_group_id: str | None = None

    if group_id and str(group_id).strip().lower() not in (
        "",
        "all",
        "all-servers",
        "all_servers",
        "none",
    ):
        target_group_id = str(group_id).strip()
        scope_label = f"Group: {target_group_id}"

    try:
        client = migrationcenter_v1.MigrationCenterClient()
        req = migrationcenter_v1.ListAssetsRequest(
            parent=parent,
            page_size=1000,
            view=migrationcenter_v1.AssetView.ASSET_VIEW_FULL,
        )
        raw_assets = list(client.list_assets(request=req))

        if target_group_id and raw_assets:
            # Resolve group ID or display name against Migration Center groups
            matched_group_slugs = {
                target_group_id.lower(),
                target_group_id.split("/")[-1].lower(),
            }
            try:
                for g in client.list_groups(parent=parent):
                    g_slug = g.name.split("/")[-1].lower()
                    g_disp = (getattr(g, "display_name", "") or "").strip().lower()
                    if (
                        target_group_id.lower() == g_slug
                        or target_group_id.lower() == g_disp
                    ):
                        matched_group_slugs.add(g_slug)
                        scope_label = (
                            f"Group: {getattr(g, 'display_name', '') or g_slug} ({g_slug})"
                        )
            except Exception:
                pass

            filtered_assets = []
            for asset in raw_assets:
                asset_groups = [
                    str(ag).split("/")[-1].lower()
                    for ag in (getattr(asset, "assigned_groups", None) or [])
                ]
                if any(slug in asset_groups for slug in matched_group_slugs):
                    filtered_assets.append(asset)
            raw_assets = filtered_assets

        if raw_assets:
            records = [
                _asset_to_vm_record(asset, idx + 1)
                for idx, asset in enumerate(raw_assets)
            ]
            return records, project_id, location, scope_label
    except Exception:
        pass

    # Fallback to session artifacts if no live assets matched
    session_records = await _load_records_from_session_artifacts(tool_context)
    return session_records, project_id, location, scope_label


def build_mc_templates_from_records(
    records: list[VMRecord],
) -> dict[str, pd.DataFrame]:
    """Builds Migration Center manual upload DataFrames (vmInfo, diskInfo, tagInfo, perfInfo)."""
    vm_rows: list[dict[str, Any]] = []
    disk_rows: list[dict[str, Any]] = []
    tag_rows: list[dict[str, Any]] = []
    perf_rows: list[dict[str, Any]] = []

    for r in records:
        vm_rows.append(
            {
                "MachineId": r.machine_id,
                "MachineName": r.machine_name,
                "PrimaryIPAddress(optional)": r.primary_ip,
                "PrimaryMACAddress(optional)": r.primary_mac,
                "PublicIPAddress(optional)": r.public_ip,
                "IpAddressListSemiColonDelimited(optional)": ";".join(r.ip_list),
                "TotalDiskAllocatedGiB": round(r.total_disk_allocated_gib, 2),
                "TotalDiskUsedGiB": round(r.total_disk_used_gib, 2),
                "MachineTypeLabel(optional)": r.machine_type_label,
                "AllocatedProcessorCoreCount": r.cores,
                "MemoryGiB": round(r.memory_gib, 2),
                "HostingLocation(optional)": r.cluster,
                "OsType(optional)": r.os_type_mc,
                "OsPublisher(optional)": r.os_publisher,
                "OsName": r.os_name,
                "OsVersion(optional)": r.os_version,
                "MachineStatus(optional)": r.power_state_mc,
                "ProvisioningState(optional)": r.provisioning_state,
                "CreateDate(optional)": r.create_date,
                "IsPhysical": "TRUE" if r.is_physical else "FALSE",
            }
        )

        for d in r.disks:
            s_gib = round(float(d.get("size_gib", 0.0)), 2)
            u_gib = min(s_gib, round(float(d.get("used_gib", 0.0)), 2))
            disk_rows.append(
                {
                    "MachineId": r.machine_id,
                    "DiskLabel": d.get("disk_label", "disk-0"),
                    "SizeInGib": max(0.0, s_gib),
                    "UsedInGib": max(0.0, u_gib),
                    "StorageTypeLabel": d.get("storage_type", "Standard") or "Standard",
                }
            )

        for k, v in r.labels.items():
            tag_rows.append(
                {
                    "MachineId": r.machine_id,
                    "Key": k,
                    "Value": v,
                }
            )

        for p in r.perf_samples:
            perf_rows.append(
                {
                    "MachineId": r.machine_id,
                    "TimeStamp": p["timestamp"],
                    "CpuUtilizationPercentage": p["cpu_pct"],
                    "MemoryUtilizationPercentage(optional)": p["mem_pct"],
                    "AvailableMemoryBytes": p["avail_mem_bytes"],
                    "DiskReadOperationsPerSec": p["disk_read_iops"],
                    "DiskWriteOperationsPerSec": p["disk_write_iops"],
                    "NetworkBytesPerSecSent": p["net_sent_bps"],
                    "NetworkBytesPerSecReceived": p["net_recv_bps"],
                }
            )

    df_vm = pd.DataFrame(vm_rows, columns=VM_INFO_COLUMNS)
    df_disk_raw = pd.DataFrame(disk_rows, columns=DISK_INFO_REQUIRED_COLUMNS)
    if not df_disk_raw.empty:
        df_disk, _, _ = validate_and_prepare_disk_info(df_disk_raw)
    else:
        df_disk = df_disk_raw
    df_tag = pd.DataFrame(tag_rows, columns=TAG_INFO_COLUMNS)
    df_perf = pd.DataFrame(perf_rows, columns=PERF_INFO_COLUMNS)

    return {
        "vmInfo.csv": df_vm,
        "diskInfo.csv": df_disk,
        "tagInfo.csv": df_tag,
        "perfInfo.csv": df_perf,
    }


def build_rvtools_xlsx_bytes(records: list[VMRecord]) -> bytes:
    """Builds an RVTools-compliant .xlsx workbook in memory matching RVTools requirements."""
    wb = openpyxl.Workbook()
    # Remove default sheet
    wb.remove(wb.active)

    sheets = {name: wb.create_sheet(title=name) for name in RVTOOLS_SHEETS}

    headers_map = {
        "vInfo": RVTOOLS_VINFO_HEADERS,
        "vDisk": RVTOOLS_VDISK_HEADERS,
        "vPartition": RVTOOLS_VPARTITION_HEADERS,
        "vCPU": RVTOOLS_VCPU_HEADERS,
        "vMemory": RVTOOLS_VMEMORY_HEADERS,
        "vNetwork": RVTOOLS_VNETWORK_HEADERS,
        "vHost": RVTOOLS_VHOST_HEADERS,
    }

    header_font = Font(bold=True)
    for name, headers in headers_map.items():
        ws = sheets[name]
        ws.append(headers)
        for cell in ws[1]:
            cell.font = header_font

    host_groups: dict[str, list[VMRecord]] = {}

    for r in records:
        host_groups.setdefault(r.host, []).append(r)
        net_1 = r.nics[0]["network"] if r.nics else "VM Network"
        dns_name = f"{r.machine_name.lower()}.local"
        provisioned_mib = r.total_disk_allocated_mib + r.memory_mib

        # 1. vInfo
        sheets["vInfo"].append(
            [
                r.machine_name,
                r.power_state_rvtools,
                "False",
                "green",
                dns_name,
                "connected",
                r.guest_state_rvtools,
                int(r.cores),
                int(r.memory_mib),
                int(r.active_memory_mib),
                max(1, len(r.nics)),
                max(1, len(r.disks)),
                int(r.total_disk_allocated_mib),
                int(provisioned_mib),
                int(r.total_disk_used_mib),
                r.primary_ip or "",
                net_1,
                r.datacenter,
                r.cluster,
                r.host,
                r.folder,
                r.os_name,
                r.os_name,
                r.vm_id,
                r.uuid,
                r.vcenter_server,
                r.vcenter_version,
            ]
        )

        # 2. vDisk & 3. vPartition
        for d in r.disks:
            cap_mib = int(d["size_mib"])
            used_mib = min(cap_mib, int(d["used_mib"]))
            free_mib = max(0, cap_mib - used_mib)
            free_pct = int(round((free_mib / cap_mib) * 100)) if cap_mib > 0 else 100

            sheets["vDisk"].append(
                [
                    r.machine_name,
                    r.power_state_rvtools,
                    d["rvtools_disk_name"],
                    int(d["disk_key"]),
                    cap_mib,
                    d["disk_mode"],
                    d["thin"],
                    d["controller"],
                    d["disk_path"],
                    None,
                    r.datacenter,
                    r.cluster,
                    r.host,
                    r.os_name,
                    r.os_name,
                    r.vm_id,
                    r.uuid,
                    r.vcenter_server,
                ]
            )

            sheets["vPartition"].append(
                [
                    r.machine_name,
                    r.power_state_rvtools,
                    int(d["disk_key"]),
                    d["mount_point"],
                    cap_mib,
                    used_mib,
                    free_mib,
                    free_pct,
                    r.os_name,
                    r.os_name,
                    r.vm_id,
                    r.uuid,
                    r.vcenter_server,
                ]
            )

        # 4. vCPU
        sheets["vCPU"].append(
            [
                r.machine_name,
                r.power_state_rvtools,
                int(r.cores),
                int(r.sockets),
                int(r.cores_per_socket),
                r.cluster,
                r.host,
                r.os_name,
                r.os_name,
                r.vm_id,
                r.uuid,
                r.vcenter_server,
            ]
        )

        # 5. vMemory
        sheets["vMemory"].append(
            [
                r.machine_name,
                r.power_state_rvtools,
                int(r.memory_mib),
                int(r.active_memory_mib),
                r.cluster,
                r.host,
                r.os_name,
                r.vm_id,
                r.uuid,
                r.vcenter_server,
            ]
        )

        # 6. vNetwork
        for nic in r.nics:
            sheets["vNetwork"].append(
                [
                    r.machine_name,
                    r.power_state_rvtools,
                    nic["label"],
                    nic["adapter"],
                    nic["network"],
                    nic["mac"],
                    nic["ipv4"],
                    nic["ipv6"],
                    r.cluster,
                    r.os_name,
                    r.os_name,
                    r.vm_id,
                    r.uuid,
                    r.vcenter_server,
                ]
            )

    # 7. vHost
    for host_name, host_vms in sorted(host_groups.items()):
        dc = host_vms[0].datacenter
        cl = host_vms[0].cluster
        esx_ver = host_vms[0].esx_version
        vm_count = len(host_vms)
        total_vcpus = sum(v.cores for v in host_vms)
        total_vram_mib = sum(v.memory_mib for v in host_vms)
        phys_cores = 48
        host_mem_mib = max(524288, total_vram_mib)
        vms_per_core = round(vm_count / phys_cores, 2)
        vcpus_per_core = round(total_vcpus / phys_cores, 2)

        sheets["vHost"].append(
            [
                host_name,
                dc,
                cl,
                "green",
                "Intel(R) Xeon(R) Gold 6248R CPU @ 3.00GHz",
                3000,
                "True",
                "True",
                2,
                24,
                phys_cores,
                55,
                int(host_mem_mib),
                75,
                4,
                2,
                int(vm_count),
                int(vm_count),
                float(vms_per_core),
                int(total_vcpus),
                float(vcpus_per_core),
                int(total_vram_mib),
                esx_ver,
                "2026-01-01 00:00:00",
                "Dell Inc.",
                "PowerEdge R740",
                "0.us.pool.ntp.org, 1.us.pool.ntp.org",
                "UTC",
            ]
        )

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _calc_series_stats(values: list[float]) -> dict[str, float]:
    """Calculates total, mean, median, skewness, std, min, p25, p75, p90, p95, max."""
    if not values:
        return {
            "total": 0.0,
            "mean": 0.0,
            "median": 0.0,
            "skew": 0.0,
            "std": 0.0,
            "min": 0.0,
            "p25": 0.0,
            "p75": 0.0,
            "p90": 0.0,
            "p95": 0.0,
            "max": 0.0,
        }
    arr = np.array(values, dtype=float)
    s = pd.Series(arr)
    std_val = float(s.std(ddof=1)) if len(arr) >= 2 else 0.0
    if np.isnan(std_val):
        std_val = 0.0

    skew_val = 0.0
    if len(arr) >= 3 and std_val > 1e-9:
        raw_skew = float(s.skew())
        if not np.isnan(raw_skew):
            skew_val = raw_skew
    elif len(arr) >= 2 and std_val > 1e-9:
        mean_v = float(np.mean(arr))
        m3 = float(np.mean((arr - mean_v) ** 3))
        m2 = float(np.mean((arr - mean_v) ** 2))
        if m2 > 1e-9:
            skew_val = m3 / (m2**1.5)

    return {
        "total": float(np.sum(arr)),
        "mean": float(np.mean(arr)),
        "median": float(np.median(arr)),
        "skew": float(skew_val),
        "std": float(std_val),
        "min": float(np.min(arr)),
        "p25": float(np.percentile(arr, 25)),
        "p75": float(np.percentile(arr, 75)),
        "p90": float(np.percentile(arr, 90)),
        "p95": float(np.percentile(arr, 95)),
        "max": float(np.max(arr)),
    }


def compute_specs_metrics(records: list[VMRecord]) -> dict[str, Any]:
    """Computes comprehensive statistical metrics, distributions, and OS breakdowns (GiB & TiB)."""
    total_vms = len(records)
    cpus = [float(r.cores) for r in records]
    mem_gib = [float(r.memory_gib) for r in records]
    mem_tib = [float(r.memory_gib) / 1024.0 for r in records]
    disk_alloc_gib = [float(r.total_disk_allocated_gib) for r in records]
    disk_alloc_tib = [float(r.total_disk_allocated_gib) / 1024.0 for r in records]
    disk_used_gib = [float(r.total_disk_used_gib) for r in records]
    disk_used_tib = [float(r.total_disk_used_gib) / 1024.0 for r in records]

    cpu_stats = _calc_series_stats(cpus)
    mem_gib_stats = _calc_series_stats(mem_gib)
    mem_tib_stats = _calc_series_stats(mem_tib)
    alloc_gib_stats = _calc_series_stats(disk_alloc_gib)
    alloc_tib_stats = _calc_series_stats(disk_alloc_tib)
    used_gib_stats = _calc_series_stats(disk_used_gib)
    used_tib_stats = _calc_series_stats(disk_used_tib)

    # Linux vs Windows vs Other breakdown
    os_breakdown: dict[str, dict[str, float]] = {}
    for fam in ["Windows", "Linux", "Other"]:
        fam_recs = [r for r in records if r.os_family == fam]
        cnt = len(fam_recs)
        if cnt == 0 and fam == "Other":
            continue
        f_cpus = sum(r.cores for r in fam_recs)
        f_mem_gib = sum(r.memory_gib for r in fam_recs)
        f_alloc_gib = sum(r.total_disk_allocated_gib for r in fam_recs)
        f_used_gib = sum(r.total_disk_used_gib for r in fam_recs)
        os_breakdown[fam] = {
            "count": float(cnt),
            "pct": (cnt / total_vms * 100.0) if total_vms > 0 else 0.0,
            "cpus": float(f_cpus),
            "avg_cpus": (f_cpus / cnt) if cnt > 0 else 0.0,
            "mem_gib": float(f_mem_gib),
            "mem_tib": float(f_mem_gib / 1024.0),
            "avg_mem_gib": (f_mem_gib / cnt) if cnt > 0 else 0.0,
            "alloc_gib": float(f_alloc_gib),
            "alloc_tib": float(f_alloc_gib / 1024.0),
            "avg_alloc_gib": (f_alloc_gib / cnt) if cnt > 0 else 0.0,
            "used_gib": float(f_used_gib),
            "used_tib": float(f_used_gib / 1024.0),
        }

    # Distribution buckets for charts
    cpu_buckets = {
        "1-2 vCPUs": sum(1 for c in cpus if c <= 2),
        "3-4 vCPUs": sum(1 for c in cpus if 2 < c <= 4),
        "5-8 vCPUs": sum(1 for c in cpus if 4 < c <= 8),
        "9-16 vCPUs": sum(1 for c in cpus if 8 < c <= 16),
        "17-32 vCPUs": sum(1 for c in cpus if 16 < c <= 32),
        "33+ vCPUs": sum(1 for c in cpus if c > 32),
    }

    mem_buckets = {
        "<=8 GiB": sum(1 for m in mem_gib if m <= 8),
        "9-16 GiB": sum(1 for m in mem_gib if 8 < m <= 16),
        "17-32 GiB": sum(1 for m in mem_gib if 16 < m <= 32),
        "33-64 GiB": sum(1 for m in mem_gib if 32 < m <= 64),
        "65-128 GiB": sum(1 for m in mem_gib if 64 < m <= 128),
        ">128 GiB": sum(1 for m in mem_gib if m > 128),
    }

    storage_buckets = {
        "<=100 GiB": sum(1 for d in disk_alloc_gib if d <= 100),
        "101-250 GiB": sum(1 for d in disk_alloc_gib if 100 < d <= 250),
        "251-500 GiB": sum(1 for d in disk_alloc_gib if 250 < d <= 500),
        "501-1024 GiB (1 TiB)": sum(1 for d in disk_alloc_gib if 500 < d <= 1024),
        ">1 TiB (>1024 GiB)": sum(1 for d in disk_alloc_gib if d > 1024),
    }

    os_names_counter = Counter(r.os_name for r in records)
    cluster_counter = Counter(r.cluster for r in records)
    power_counter = Counter(r.power_state_rvtools for r in records)
    total_disks = sum(len(r.disks) for r in records)

    return {
        "total_vms": total_vms,
        "total_disks": total_disks,
        "cpu": cpu_stats,
        "mem_gib": mem_gib_stats,
        "mem_tib": mem_tib_stats,
        "alloc_gib": alloc_gib_stats,
        "alloc_tib": alloc_tib_stats,
        "used_gib": used_gib_stats,
        "used_tib": used_tib_stats,
        "os_breakdown": os_breakdown,
        "cpu_buckets": cpu_buckets,
        "mem_buckets": mem_buckets,
        "storage_buckets": storage_buckets,
        "top_os": os_names_counter.most_common(10),
        "top_clusters": cluster_counter.most_common(10),
        "power_states": dict(power_counter),
    }


def _render_ascii_bar_chart(
    title: str, buckets: dict[str, int], total: int, width: int = 28
) -> str:
    lines = [f"```text", f"{title}", "-" * (width + 38)]
    max_val = max(buckets.values()) if buckets and max(buckets.values()) > 0 else 1
    for label, count in buckets.items():
        pct = (count / total * 100.0) if total > 0 else 0.0
        bar_len = int(round((count / max_val) * width)) if count > 0 else 0
        bar = "█" * bar_len + "░" * (width - bar_len)
        lines.append(f"{label:<22} | {bar} | {count:>5,} ({pct:>5.1f}%)")
    lines.append("```")
    return "\n".join(lines)


def build_specs_snapshot_markdown(
    records: list[VMRecord],
    project_id: str,
    location: str,
    scope_label: str,
) -> str:
    """Generates a comprehensive Markdown specs snapshot with tables, Mermaid charts, and ASCII bar histograms."""
    m = compute_specs_metrics(records)
    total_vms = m["total_vms"]
    cpu = m["cpu"]
    mg = m["mem_gib"]
    mt = m["mem_tib"]
    ag = m["alloc_gib"]
    at = m["alloc_tib"]
    ug = m["used_gib"]
    ut = m["used_tib"]
    os_b = m["os_breakdown"]
    win = os_b.get("Windows", {"count": 0, "pct": 0.0})
    lin = os_b.get("Linux", {"count": 0, "pct": 0.0})

    now_str = datetime.datetime.now(tz=datetime.timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )

    def _skew_desc(val: float) -> str:
        if val > 0.5:
            return "Right-skewed"
        if val < -0.5:
            return "Left-skewed"
        return "Symmetric"

    lines = [
        "# Migration Center Infrastructure Specs Snapshot",
        "",
        f"- **Project**: `{project_id}`",
        f"- **Location**: `{location}`",
        f"- **Scope**: **{scope_label}**",
        f"- **Generated At**: `{now_str}`",
        f"- **Total VMs / Servers**: **{total_vms:,}** ({int(win['count']):,} Windows / {int(lin['count']):,} Linux)",
        f"- **Total Attached Disks**: **{m['total_disks']:,}**",
        "",
        "---",
        "",
        "## 1. Executive Capacity Summary (GiB & TiB)",
        "",
        "| Resource Dimension | Total Capacity | Average (Mean) / VM | Median (P50) / VM | Skewness (Distribution) | Min / Max per VM |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
        f"| **Compute (vCPUs)** | **{int(cpu['total']):,} vCPUs** | {cpu['mean']:.2f} vCPUs | {cpu['median']:.1f} vCPUs | `{cpu['skew']:+.2f}` ({_skew_desc(cpu['skew'])}) | {int(cpu['min'])} / {int(cpu['max'])} vCPUs |",
        f"| **Memory (RAM)** | **{mg['total']:,.2f} GiB** (`{mt['total']:,.3f} TiB`) | {mg['mean']:,.2f} GiB (`{mt['mean']:,.4f} TiB`) | {mg['median']:,.2f} GiB (`{mt['median']:,.4f} TiB`) | `{mg['skew']:+.2f}` ({_skew_desc(mg['skew'])}) | {mg['min']:,.1f} / {mg['max']:,.1f} GiB |",
        f"| **Allocated Storage** | **{ag['total']:,.2f} GiB** (`{at['total']:,.3f} TiB`) | {ag['mean']:,.2f} GiB (`{at['mean']:,.4f} TiB`) | {ag['median']:,.2f} GiB (`{at['median']:,.4f} TiB`) | `{ag['skew']:+.2f}` ({_skew_desc(ag['skew'])}) | {ag['min']:,.1f} / {ag['max']:,.1f} GiB |",
        f"| **Used Storage** | **{ug['total']:,.2f} GiB** (`{ut['total']:,.3f} TiB`) | {ug['mean']:,.2f} GiB (`{ut['mean']:,.4f} TiB`) | {ug['median']:,.2f} GiB (`{ut['median']:,.4f} TiB`) | `{ug['skew']:+.2f}` ({_skew_desc(ug['skew'])}) | {ug['min']:,.1f} / {ug['max']:,.1f} GiB |",
        "",
        "### Detailed Percentile & Dispersion Table",
        "",
        "| Metric | Total | Mean | Median (P50) | Skewness | Std Dev | Min | P25 | P75 | P90 | P95 | Max |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| **vCPUs / VM** | {int(cpu['total']):,} | {cpu['mean']:.2f} | {cpu['median']:.2f} | {cpu['skew']:+.2f} | {cpu['std']:.2f} | {cpu['min']:.0f} | {cpu['p25']:.1f} | {cpu['p75']:.1f} | {cpu['p90']:.1f} | {cpu['p95']:.1f} | {cpu['max']:.0f} |",
        f"| **Memory (GiB)** | {mg['total']:,.2f} | {mg['mean']:,.2f} | {mg['median']:,.2f} | {mg['skew']:+.2f} | {mg['std']:,.2f} | {mg['min']:,.2f} | {mg['p25']:,.2f} | {mg['p75']:,.2f} | {mg['p90']:,.2f} | {mg['p95']:,.2f} | {mg['max']:,.2f} |",
        f"| **Memory (TiB)** | {mt['total']:,.3f} | {mt['mean']:,.4f} | {mt['median']:,.4f} | {mt['skew']:+.2f} | {mt['std']:,.4f} | {mt['min']:,.4f} | {mt['p25']:,.4f} | {mt['p75']:,.4f} | {mt['p90']:,.4f} | {mt['p95']:,.4f} | {mt['max']:,.4f} |",
        f"| **Allocated Storage (GiB)** | {ag['total']:,.2f} | {ag['mean']:,.2f} | {ag['median']:,.2f} | {ag['skew']:+.2f} | {ag['std']:,.2f} | {ag['min']:,.2f} | {ag['p25']:,.2f} | {ag['p75']:,.2f} | {ag['p90']:,.2f} | {ag['p95']:,.2f} | {ag['max']:,.2f} |",
        f"| **Allocated Storage (TiB)** | {at['total']:,.3f} | {at['mean']:,.4f} | {at['median']:,.4f} | {at['skew']:+.2f} | {at['std']:,.4f} | {at['min']:,.4f} | {at['p25']:,.4f} | {at['p75']:,.4f} | {at['p90']:,.4f} | {at['p95']:,.4f} | {at['max']:,.4f} |",
        f"| **Used Storage (GiB)** | {ug['total']:,.2f} | {ug['mean']:,.2f} | {ug['median']:,.2f} | {ug['skew']:+.2f} | {ug['std']:,.2f} | {ug['min']:,.2f} | {ug['p25']:,.2f} | {ug['p75']:,.2f} | {ug['p90']:,.2f} | {ug['p95']:,.2f} | {ug['max']:,.2f} |",
        f"| **Used Storage (TiB)** | {ut['total']:,.3f} | {ut['mean']:,.4f} | {ut['median']:,.4f} | {ut['skew']:+.2f} | {ut['std']:,.4f} | {ut['min']:,.4f} | {ut['p25']:,.4f} | {ut['p75']:,.4f} | {ut['p90']:,.4f} | {ut['p95']:,.4f} | {ut['max']:,.4f} |",
        "",
        "---",
        "",
        "## 2. Linux vs. Windows Workload Breakdown",
        "",
        "| OS Family | VMs | Share (%) | Total vCPUs | Avg vCPUs/VM | Total Memory (GiB / TiB) | Allocated Storage (GiB / TiB) | Used Storage (GiB / TiB) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    for fam, stats in os_b.items():
        lines.append(
            f"| **{fam}** | {int(stats['count']):,} | {stats['pct']:.1f}% | {int(stats['cpus']):,} | {stats['avg_cpus']:.2f} | "
            f"{stats['mem_gib']:,.2f} GiB (`{stats['mem_tib']:,.3f} TiB`) | "
            f"{stats['alloc_gib']:,.2f} GiB (`{stats['alloc_tib']:,.3f} TiB`) | "
            f"{stats['used_gib']:,.2f} GiB (`{stats['used_tib']:,.3f} TiB`) |"
        )

    lines.extend(
        [
            "",
            "### OS Distribution Chart (Linux vs. Windows)",
            "",
            "```mermaid",
            "pie showData",
            '    title "VMs by Operating System Family (Linux vs. Windows)"',
        ]
    )
    for fam, stats in os_b.items():
        if stats["count"] > 0:
            lines.append(f'    "{fam}" : {int(stats["count"])}')
    lines.extend(
        [
            "```",
            "",
            "---",
            "",
            "## 3. Resource Distribution Charts & Histograms",
            "",
            "### 3.1 vCPUs per VM Distribution",
            "",
            _render_ascii_bar_chart(
                "vCPU Count per VM Distribution", m["cpu_buckets"], total_vms
            ),
            "",
            "```mermaid",
            "xychart-beta",
            '    title "vCPUs per VM Distribution"',
            f'    x-axis [{", ".join(f"{chr(34)}{k}{chr(34)}" for k in m["cpu_buckets"].keys())}]',
            '    y-axis "Number of VMs"',
            f'    bar [{", ".join(str(v) for v in m["cpu_buckets"].values())}]',
            "```",
            "",
            "### 3.2 Memory (GiB) per VM Distribution",
            "",
            _render_ascii_bar_chart(
                "Memory (GiB) per VM Distribution", m["mem_buckets"], total_vms
            ),
            "",
            "```mermaid",
            "xychart-beta",
            '    title "Memory (GiB) per VM Distribution"',
            f'    x-axis [{", ".join(f"{chr(34)}{k}{chr(34)}" for k in m["mem_buckets"].keys())}]',
            '    y-axis "Number of VMs"',
            f'    bar [{", ".join(str(v) for v in m["mem_buckets"].values())}]',
            "```",
            "",
            "### 3.3 Allocated Storage (GiB / TiB) per VM Distribution",
            "",
            _render_ascii_bar_chart(
                "Allocated Storage (GiB / TiB) per VM Distribution",
                m["storage_buckets"],
                total_vms,
            ),
            "",
            "```mermaid",
            "xychart-beta",
            '    title "Allocated Storage per VM Distribution"',
            f'    x-axis [{", ".join(f"{chr(34)}{k}{chr(34)}" for k in m["storage_buckets"].keys())}]',
            '    y-axis "Number of VMs"',
            f'    bar [{", ".join(str(v) for v in m["storage_buckets"].values())}]',
            "```",
            "",
            "---",
            "",
            "## 4. Top Operating Systems & Cluster Breakdown",
            "",
            "### Top Operating Systems",
            "",
            "| Operating System | VM Count | Share (%) |",
            "| :--- | ---: | ---: |",
        ]
    )

    for os_n, cnt in m["top_os"]:
        pct = (cnt / total_vms * 100.0) if total_vms > 0 else 0.0
        lines.append(f"| {os_n} | {cnt:,} | {pct:.1f}% |")

    lines.extend(
        [
            "",
            "### Top Clusters / Locations",
            "",
            "| Cluster / Location | VM Count | Share (%) |",
            "| :--- | ---: | ---: |",
        ]
    )
    for cl_n, cnt in m["top_clusters"]:
        pct = (cnt / total_vms * 100.0) if total_vms > 0 else 0.0
        lines.append(f"| {cl_n} | {cnt:,} | {pct:.1f}% |")

    return "\n".join(lines) + "\n"


def _pdf_escape(text: str) -> str:
    safe = (
        str(text)
        .encode("ascii", errors="replace")
        .decode("ascii")
        .replace("\\", "\\\\")
        .replace("(", "\\(")
        .replace(")", "\\)")
    )
    return safe


class _SimpleVectorPDF:
    """Lightweight, zero-dependency PDF 1.4 vector generator supporting multi-page text, tables, and colored bar charts."""

    def __init__(self, width: int = 612, height: int = 792) -> None:
        self.width = width
        self.height = height
        self.pages: list[list[str]] = [[]]

    @property
    def cmds(self) -> list[str]:
        return self.pages[-1]

    def new_page(self) -> None:
        self.pages.append([])

    def rect(
        self,
        x: float,
        y_top: float,
        w: float,
        h: float,
        fill_rgb: tuple[float, float, float] | None = None,
        stroke_rgb: tuple[float, float, float] | None = None,
        line_width: float = 0.6,
    ) -> None:
        y = self.height - y_top - h
        self.cmds.append("q")
        self.cmds.append(f"{line_width:.2f} w")
        if fill_rgb and stroke_rgb:
            self.cmds.append(
                f"{fill_rgb[0]:.3f} {fill_rgb[1]:.3f} {fill_rgb[2]:.3f} rg "
                f"{stroke_rgb[0]:.3f} {stroke_rgb[1]:.3f} {stroke_rgb[2]:.3f} RG "
                f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re B"
            )
        elif fill_rgb:
            self.cmds.append(
                f"{fill_rgb[0]:.3f} {fill_rgb[1]:.3f} {fill_rgb[2]:.3f} rg "
                f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re f"
            )
        elif stroke_rgb:
            self.cmds.append(
                f"{stroke_rgb[0]:.3f} {stroke_rgb[1]:.3f} {stroke_rgb[2]:.3f} RG "
                f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re S"
            )
        self.cmds.append("Q")

    def text(
        self,
        x: float,
        y_top: float,
        content: str,
        size: float = 9.0,
        bold: bool = False,
        rgb: tuple[float, float, float] = (0.1, 0.12, 0.16),
    ) -> None:
        y = self.height - y_top
        font_tag = "/F2" if bold else "/F1"
        self.cmds.append("q")
        self.cmds.append(f"{rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg")
        self.cmds.append(
            f"BT {font_tag} {size:.1f} Tf {x:.2f} {y:.2f} Td ({_pdf_escape(content)}) Tj ET"
        )
        self.cmds.append("Q")

    def draw_horizontal_bar_chart(
        self,
        x: float,
        y_top: float,
        w: float,
        title: str,
        buckets: dict[str, int],
        total: int,
        bar_color: tuple[float, float, float] = (0.15, 0.45, 0.82),
    ) -> float:
        """Draws a titled horizontal bar chart and returns the new y_top below the chart."""
        self.text(x, y_top + 11, title, size=10.5, bold=True, rgb=(0.08, 0.18, 0.36))
        curr_y = y_top + 20
        max_v = max(buckets.values()) if buckets and max(buckets.values()) > 0 else 1
        label_w = 120.0
        bar_max_w = w - label_w - 95.0

        for label, count in buckets.items():
            pct = (count / total * 100.0) if total > 0 else 0.0
            self.text(x + 4, curr_y + 10, label[:22], size=8.5, rgb=(0.2, 0.22, 0.25))
            # Track background
            self.rect(
                x + label_w,
                curr_y + 2,
                bar_max_w,
                10,
                fill_rgb=(0.93, 0.95, 0.97),
            )
            # Active bar
            fill_w = max(2.0, (count / max_v) * bar_max_w) if count > 0 else 0.0
            if fill_w > 0:
                self.rect(
                    x + label_w,
                    curr_y + 2,
                    fill_w,
                    10,
                    fill_rgb=bar_color,
                )
            self.text(
                x + label_w + bar_max_w + 6,
                curr_y + 10,
                f"{count:,} ({pct:.1f}%)",
                size=8.2,
                bold=True,
                rgb=(0.15, 0.2, 0.3),
            )
            curr_y += 15
        return curr_y + 8

    def to_bytes(self) -> bytes:
        objects: list[bytes] = []

        def add_obj(data: bytes) -> int:
            objects.append(data)
            return len(objects)

        font_regular_id = add_obj(
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
        )
        font_bold_id = add_obj(
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>"
        )

        pages_placeholder_id = add_obj(b"")
        page_ids: list[int] = []

        for page_cmds in self.pages:
            stream_bytes = "\n".join(page_cmds).encode("ascii", errors="replace")
            content_id = add_obj(
                f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
                + stream_bytes
                + b"\nendstream"
            )
            page_dict = (
                f"<< /Type /Page /Parent {pages_placeholder_id} 0 R "
                f"/MediaBox [0 0 {self.width} {self.height}] "
                f"/Resources << /Font << /F1 {font_regular_id} 0 R /F2 {font_bold_id} 0 R >> >> "
                f"/Contents {content_id} 0 R >>"
            ).encode("ascii")
            page_ids.append(add_obj(page_dict))

        kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
        objects[pages_placeholder_id - 1] = (
            f"<< /Type /Pages /Kids [{kids_str}] /Count {len(page_ids)} >>"
        ).encode("ascii")

        catalog_id = add_obj(
            f"<< /Type /Catalog /Pages {pages_placeholder_id} 0 R >>".encode("ascii")
        )

        out = io.BytesIO()
        out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: list[int] = []
        for idx, obj_bytes in enumerate(objects, start=1):
            offsets.append(out.tell())
            out.write(f"{idx} 0 obj\n".encode("ascii"))
            out.write(obj_bytes)
            out.write(b"\nendobj\n")

        xref_pos = out.tell()
        out.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
        out.write(b"0000000000 65535 f \n")
        for off in offsets:
            out.write(f"{off:010d} 00000 n \n".encode("ascii"))

        out.write(
            f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        return out.getvalue()


def build_specs_snapshot_pdf(
    records: list[VMRecord],
    project_id: str,
    location: str,
    scope_label: str,
) -> bytes:
    """Builds a 2-page PDF report with KPI cards, statistical tables (GiB & TiB), and vector bar charts."""
    m = compute_specs_metrics(records)
    total_vms = m["total_vms"]
    cpu = m["cpu"]
    mg = m["mem_gib"]
    mt = m["mem_tib"]
    ag = m["alloc_gib"]
    at = m["alloc_tib"]
    ug = m["used_gib"]
    ut = m["used_tib"]
    os_b = m["os_breakdown"]
    win = os_b.get(
        "Windows",
        {
            "count": 0.0,
            "pct": 0.0,
            "cpus": 0.0,
            "mem_gib": 0.0,
            "mem_tib": 0.0,
            "alloc_gib": 0.0,
            "alloc_tib": 0.0,
            "used_gib": 0.0,
            "used_tib": 0.0,
        },
    )
    lin = os_b.get(
        "Linux",
        {
            "count": 0.0,
            "pct": 0.0,
            "cpus": 0.0,
            "mem_gib": 0.0,
            "mem_tib": 0.0,
            "alloc_gib": 0.0,
            "alloc_tib": 0.0,
            "used_gib": 0.0,
            "used_tib": 0.0,
        },
    )

    pdf = _SimpleVectorPDF()

    # --- PAGE 1: Executive Overview, Statistical Table, Linux vs Windows Breakdown ---
    pdf.rect(0, 0, 612, 64, fill_rgb=(0.09, 0.21, 0.38))
    pdf.text(
        28,
        26,
        "GCP Migration Center - Infrastructure Specs Snapshot",
        size=15,
        bold=True,
        rgb=(1.0, 1.0, 1.0),
    )
    pdf.text(
        28,
        45,
        f"Project: {project_id}  |  Location: {location}  |  Scope: {scope_label}  |  VMs: {total_vms:,}",
        size=9.0,
        rgb=(0.85, 0.91, 0.98),
    )

    # 4 KPI Cards
    cards = [
        (
            "TOTAL SERVERS / VMS",
            f"{total_vms:,} VMs",
            f"Win: {int(win['count']):,} ({win['pct']:.0f}%) | Linux: {int(lin['count']):,} ({lin['pct']:.0f}%)",
        ),
        (
            "TOTAL COMPUTE (vCPUs)",
            f"{int(cpu['total']):,} vCPUs",
            f"Avg: {cpu['mean']:.1f} | Med: {cpu['median']:.1f} | Skew: {cpu['skew']:+.2f}",
        ),
        (
            "TOTAL MEMORY (GiB / TiB)",
            f"{mg['total']:,.1f} GiB",
            f"{mt['total']:,.2f} TiB | Avg: {mg['mean']:.1f} GiB",
        ),
        (
            "ALLOCATED STORAGE",
            f"{at['total']:,.2f} TiB",
            f"{ag['total']:,.1f} GiB | Used: {ut['total']:,.2f} TiB",
        ),
    ]
    for idx, (ctitle, cval, csub) in enumerate(cards):
        cx = 28 + idx * 140
        pdf.rect(
            cx,
            76,
            132,
            54,
            fill_rgb=(0.95, 0.97, 1.0),
            stroke_rgb=(0.78, 0.84, 0.92),
        )
        pdf.text(cx + 7, 90, ctitle, size=7.2, bold=True, rgb=(0.25, 0.35, 0.50))
        pdf.text(cx + 7, 108, cval, size=12.0, bold=True, rgb=(0.08, 0.18, 0.36))
        pdf.text(cx + 7, 122, csub, size=7.0, rgb=(0.30, 0.35, 0.42))

    # Section 1: Statistical Metrics Table
    y = 148
    pdf.text(
        28,
        y,
        "1. Statistical Capacity & Distribution Metrics (CPU, Memory, Storage in GiB & TiB)",
        size=10.5,
        bold=True,
        rgb=(0.08, 0.18, 0.36),
    )
    y += 8
    pdf.rect(28, y, 556, 16, fill_rgb=(0.15, 0.30, 0.52))
    col_x = [32, 162, 232, 288, 344, 392, 438, 484, 534]
    headers = [
        "Metric",
        "Total",
        "Average",
        "Median",
        "Skew",
        "StdDev",
        "P25",
        "P95",
        "Max",
    ]
    for cx, h_text in zip(col_x, headers):
        pdf.text(cx, y + 11, h_text, size=8.0, bold=True, rgb=(1.0, 1.0, 1.0))
    y += 16

    stat_rows = [
        (
            "vCPUs / VM",
            f"{int(cpu['total']):,}",
            f"{cpu['mean']:.2f}",
            f"{cpu['median']:.1f}",
            f"{cpu['skew']:+.2f}",
            f"{cpu['std']:.2f}",
            f"{cpu['p25']:.1f}",
            f"{cpu['p95']:.1f}",
            f"{cpu['max']:.0f}",
        ),
        (
            "Memory (GiB)",
            f"{mg['total']:,.1f}",
            f"{mg['mean']:,.2f}",
            f"{mg['median']:,.1f}",
            f"{mg['skew']:+.2f}",
            f"{mg['std']:,.1f}",
            f"{mg['p25']:,.1f}",
            f"{mg['p95']:,.1f}",
            f"{mg['max']:,.1f}",
        ),
        (
            "Memory (TiB)",
            f"{mt['total']:,.3f}",
            f"{mt['mean']:,.4f}",
            f"{mt['median']:,.4f}",
            f"{mt['skew']:+.2f}",
            f"{mt['std']:,.4f}",
            f"{mt['p25']:,.4f}",
            f"{mt['p95']:,.4f}",
            f"{mt['max']:,.3f}",
        ),
        (
            "Allocated Storage (GiB)",
            f"{ag['total']:,.1f}",
            f"{ag['mean']:,.1f}",
            f"{ag['median']:,.1f}",
            f"{ag['skew']:+.2f}",
            f"{ag['std']:,.1f}",
            f"{ag['p25']:,.1f}",
            f"{ag['p95']:,.1f}",
            f"{ag['max']:,.1f}",
        ),
        (
            "Allocated Storage (TiB)",
            f"{at['total']:,.3f}",
            f"{at['mean']:,.4f}",
            f"{at['median']:,.4f}",
            f"{at['skew']:+.2f}",
            f"{at['std']:,.4f}",
            f"{at['p25']:,.4f}",
            f"{at['p95']:,.4f}",
            f"{at['max']:,.3f}",
        ),
        (
            "Used Storage (GiB)",
            f"{ug['total']:,.1f}",
            f"{ug['mean']:,.1f}",
            f"{ug['median']:,.1f}",
            f"{ug['skew']:+.2f}",
            f"{ug['std']:,.1f}",
            f"{ug['p25']:,.1f}",
            f"{ug['p95']:,.1f}",
            f"{ug['max']:,.1f}",
        ),
        (
            "Used Storage (TiB)",
            f"{ut['total']:,.3f}",
            f"{ut['mean']:,.4f}",
            f"{ut['median']:,.4f}",
            f"{ut['skew']:+.2f}",
            f"{ut['std']:,.4f}",
            f"{ut['p25']:,.4f}",
            f"{ut['p95']:,.4f}",
            f"{ut['max']:,.3f}",
        ),
    ]
    for r_idx, row_vals in enumerate(stat_rows):
        bg = (0.96, 0.98, 1.0) if r_idx % 2 == 0 else (1.0, 1.0, 1.0)
        pdf.rect(28, y, 556, 15, fill_rgb=bg, stroke_rgb=(0.88, 0.91, 0.95))
        for c_idx, (cx, val_str) in enumerate(zip(col_x, row_vals)):
            pdf.text(cx, y + 10.5, val_str, size=8.0, bold=(c_idx == 0))
        y += 15

    # Section 2: Linux vs Windows Table & Stacked Comparison Bars
    y += 18
    pdf.text(
        28,
        y,
        "2. Linux vs. Windows Workload & Resource Breakdown (GiB & TiB)",
        size=10.5,
        bold=True,
        rgb=(0.08, 0.18, 0.36),
    )
    y += 8
    pdf.rect(28, y, 556, 16, fill_rgb=(0.15, 0.30, 0.52))
    os_col_x = [32, 105, 165, 230, 345, 465]
    os_headers = [
        "OS Family",
        "VMs (%)",
        "Total vCPUs",
        "Memory (GiB / TiB)",
        "Alloc Disk (GiB / TiB)",
        "Used Disk (GiB / TiB)",
    ]
    for cx, h_text in zip(os_col_x, os_headers):
        pdf.text(cx, y + 11, h_text, size=8.0, bold=True, rgb=(1.0, 1.0, 1.0))
    y += 16

    for r_idx, (fam, st) in enumerate(os_b.items()):
        bg = (0.96, 0.98, 1.0) if r_idx % 2 == 0 else (1.0, 1.0, 1.0)
        pdf.rect(28, y, 556, 15, fill_rgb=bg, stroke_rgb=(0.88, 0.91, 0.95))
        row_Texts = [
            fam,
            f"{int(st['count']):,} ({st['pct']:.1f}%)",
            f"{int(st['cpus']):,} ({st['avg_cpus']:.1f}/VM)",
            f"{st['mem_gib']:,.1f} GiB / {st['mem_tib']:,.2f} TiB",
            f"{st['alloc_gib']:,.1f} GiB / {st['alloc_tib']:,.2f} TiB",
            f"{st['used_gib']:,.1f} GiB / {st['used_tib']:,.2f} TiB",
        ]
        for c_idx, (cx, val_str) in enumerate(zip(os_col_x, row_Texts)):
            pdf.text(cx, y + 10.5, val_str, size=7.8, bold=(c_idx == 0))
        y += 15

    # Visual Stacked Proportional Bars for Windows vs Linux
    y += 18
    pdf.text(
        28,
        y,
        "Visual Comparison: Windows (Blue) vs. Linux (Teal) Resource Proportions",
        size=9.5,
        bold=True,
        rgb=(0.08, 0.18, 0.36),
    )
    y += 10
    win_color = (0.16, 0.44, 0.80)
    lin_color = (0.12, 0.65, 0.55)
    comparisons = [
        ("VM Count", win["count"], lin["count"]),
        ("Total vCPUs", win["cpus"], lin["cpus"]),
        ("Memory (GiB)", win["mem_gib"], lin["mem_gib"]),
        ("Storage (GiB)", win["alloc_gib"], lin["alloc_gib"]),
    ]
    for label, w_val, l_val in comparisons:
        tot = max(1e-9, w_val + l_val)
        w_pct = w_val / tot
        l_pct = l_val / tot
        bar_w = 340.0
        pdf.text(32, y + 10, label, size=8.5, bold=True)
        w_px = bar_w * w_pct
        l_px = bar_w * l_pct
        if w_px > 0:
            pdf.rect(125, y + 1, w_px, 11, fill_rgb=win_color)
        if l_px > 0:
            pdf.rect(125 + w_px, y + 1, l_px, 11, fill_rgb=lin_color)
        pdf.text(
            472,
            y + 10,
            f"Win: {w_pct * 100:.1f}% | Linux: {l_pct * 100:.1f}%",
            size=8.0,
        )
        y += 16

    # --- PAGE 2: Distribution Histograms (vCPU, Memory, Storage, Top OS) ---
    y += 12
    y = pdf.draw_horizontal_bar_chart(
        28,
        y,
        556,
        "3. vCPUs per VM Distribution Chart",
        m["cpu_buckets"],
        total_vms,
        bar_color=(0.16, 0.44, 0.80),
    )
    y = pdf.draw_horizontal_bar_chart(
        28,
        y,
        556,
        "4. Memory (GiB) per VM Distribution Chart",
        m["mem_buckets"],
        total_vms,
        bar_color=(0.12, 0.60, 0.52),
    )

    pdf.new_page()
    pdf.rect(0, 0, 612, 50, fill_rgb=(0.09, 0.21, 0.38))
    pdf.text(
        28,
        30,
        f"Storage & Operating System Distributions - {scope_label}",
        size=13,
        bold=True,
        rgb=(1.0, 1.0, 1.0),
    )
    y2 = 68
    y2 = pdf.draw_horizontal_bar_chart(
        28,
        y2,
        556,
        "5. Allocated Storage (GiB / TiB) per VM Distribution Chart",
        m["storage_buckets"],
        total_vms,
        bar_color=(0.45, 0.32, 0.72),
    )
    top_os_buckets = {k[:22]: v for k, v in m["top_os"][:8]}
    y2 = pdf.draw_horizontal_bar_chart(
        28,
        y2,
        556,
        "6. Top Operating Systems Breakdown Chart",
        top_os_buckets,
        total_vms,
        bar_color=(0.82, 0.42, 0.18),
    )
    top_cluster_buckets = {k[:22]: v for k, v in m["top_clusters"][:8]}
    y2 = pdf.draw_horizontal_bar_chart(
        28,
        y2,
        556,
        "7. Top Clusters / Hosting Locations Chart",
        top_cluster_buckets,
        total_vms,
        bar_color=(0.22, 0.52, 0.36),
    )

    return pdf.to_bytes()


def _sanitize_export_prefix(prefix: str | None, group_id: str | None) -> str:
    if prefix:
        cleaned = re.sub(r"[^a-zA-Z0-9_/-]", "_", prefix.strip().strip("/"))
        cleaned = cleaned.replace("..", "_")
        if cleaned:
            return cleaned
    slug = "all-servers"
    if group_id and str(group_id).strip():
        slug = re.sub(
            r"[^a-zA-Z0-9_-]", "-", str(group_id).strip().lower()
        ).strip("-")
    ts = time.strftime("%Y%m%d-%H%M%S")
    return f"exports/{slug}-{ts}"


async def _save_and_upload_artifact(
    filename: str,
    data_bytes: bytes,
    content_type: str,
    gcs_prefix: str,
    tool_context: ToolContext | None,
    is_text: bool = False,
) -> str:
    """Saves artifact to ADK session (if tool_context present) and uploads to project GCS bucket."""
    if tool_context:
        try:
            if is_text:
                part = types.Part(text=data_bytes.decode("utf-8"))
            else:
                part = types.Part.from_bytes(data=data_bytes, mime_type=content_type)
            await tool_context.save_artifact(filename, part)
        except Exception:
            pass

    gcs_path = f"{gcs_prefix}/{filename}"
    return write_gcs_bytes(gcs_path, data_bytes, content_type=content_type)


async def export_to_migration_center_templates(
    group_id: str | None = None,
    export_prefix: str | None = None,
    include_rvtools: bool = False,
    tool_context: ToolContext | None = None,
) -> str:
    """Exports all servers (or a specific group of VMs) to Migration Center data templates (vmInfo.csv, diskInfo.csv, tagInfo.csv, perfInfo.csv) along with a high-level specs snapshot (specs_snapshot.md and specs_snapshot.pdf) to the project's Cloud Storage bucket.

    Args:
        group_id: Optional group ID or display name to filter VMs (e.g., 'all-servers', 'windows-servers', 'linux-servers'). Leave None or 'all' to export all servers.
        export_prefix: Optional GCS folder prefix inside the project bucket.
        include_rvtools: If True, also exports rvtools.xlsx into the same GCS export directory.
        tool_context: The ADK tool context.

    Returns:
        Summary of exported files, GCS URIs, and high-level infrastructure metrics.
    """
    records, project_id, location, scope_label = await fetch_vm_records(
        group_id=group_id, tool_context=tool_context
    )
    if not records:
        return (
            f"Error: No VMs found for scope '{scope_label}' in Migration Center "
            f"(or session artifacts). Verify the group name or import servers first."
        )

    gcs_prefix = _sanitize_export_prefix(export_prefix, group_id)
    if tool_context is not None and getattr(tool_context, "state", None) is not None:
        try:
            tool_context.state["last_export_prefix"] = gcs_prefix
        except Exception:
            pass
    templates = build_mc_templates_from_records(records)
    md_report = build_specs_snapshot_markdown(
        records, project_id, location, scope_label
    )
    pdf_bytes = build_specs_snapshot_pdf(records, project_id, location, scope_label)

    uploaded_uris: list[str] = []
    try:
        for fname, df in templates.items():
            csv_bytes = df.to_csv(index=False).encode("utf-8")
            uri = await _save_and_upload_artifact(
                fname,
                csv_bytes,
                "text/csv",
                gcs_prefix,
                tool_context,
                is_text=True,
            )
            uploaded_uris.append(f"- `{fname}` ({len(df):,} rows): `{uri}`")

        if include_rvtools:
            xlsx_bytes = build_rvtools_xlsx_bytes(records)
            xlsx_uri = await _save_and_upload_artifact(
                "rvtools.xlsx",
                xlsx_bytes,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                gcs_prefix,
                tool_context,
                is_text=False,
            )
            uploaded_uris.append(
                f"- `rvtools.xlsx` ({len(records):,} VMs across 7 RVTools tabs): `{xlsx_uri}`"
            )

        md_uri = await _save_and_upload_artifact(
            "specs_snapshot.md",
            md_report.encode("utf-8"),
            "text/markdown",
            gcs_prefix,
            tool_context,
            is_text=True,
        )
        uploaded_uris.append(f"- `specs_snapshot.md` (Markdown Report): `{md_uri}`")

        pdf_uri = await _save_and_upload_artifact(
            "specs_snapshot.pdf",
            pdf_bytes,
            "application/pdf",
            gcs_prefix,
            tool_context,
            is_text=False,
        )
        uploaded_uris.append(f"- `specs_snapshot.pdf` (PDF Visual Report): `{pdf_uri}`")
    except Exception as e:
        return f"Error uploading Migration Center export files to Cloud Storage: {e}"

    bucket_name = get_bucket_name()
    metrics = compute_specs_metrics(records)
    cpu = metrics["cpu"]
    mg = metrics["mem_gib"]
    mt = metrics["mem_tib"]
    ag = metrics["alloc_gib"]
    at = metrics["alloc_tib"]

    return (
        f"### Migration Center Templates & Specs Snapshot Export Complete\n"
        f"- **Scope**: {scope_label} (**{len(records):,} VMs**)\n"
        f"- **GCS Bucket**: `gs://{bucket_name}/{gcs_prefix}/`\n"
        f"- **Compute**: {int(cpu['total']):,} vCPUs (Avg: {cpu['mean']:.2f}, Median: {cpu['median']:.1f}, Skew: {cpu['skew']:+.2f})\n"
        f"- **Memory**: {mg['total']:,.2f} GiB / {mt['total']:,.3f} TiB (Avg: {mg['mean']:,.2f} GiB, Median: {mg['median']:,.2f} GiB, Skew: {mg['skew']:+.2f})\n"
        f"- **Allocated Storage**: {ag['total']:,.2f} GiB / {at['total']:,.3f} TiB (Avg: {ag['mean']:,.2f} GiB, Median: {ag['median']:,.2f} GiB, Skew: {ag['skew']:+.2f})\n\n"
        f"#### Exported Files in Cloud Storage:\n" + "\n".join(uploaded_uris)
    )


async def export_to_rvtools_xlsx(
    group_id: str | None = None,
    export_prefix: str | None = None,
    tool_context: ToolContext | None = None,
) -> str:
    """Exports all servers (or a specific group of VMs) as an RVTools-compliant .xlsx workbook (rvtools.xlsx) alongside a high-level specs snapshot (specs_snapshot.md and specs_snapshot.pdf) to the project's Cloud Storage bucket.

    Args:
        group_id: Optional group ID or display name to filter VMs (e.g., 'all-servers', 'windows-servers', 'linux-servers'). Leave None or 'all' to export all servers.
        export_prefix: Optional GCS folder prefix inside the project bucket.
        tool_context: The ADK tool context.

    Returns:
        Summary of the exported RVTools .xlsx file, specs snapshot reports, and GCS URIs.
    """
    records, project_id, location, scope_label = await fetch_vm_records(
        group_id=group_id, tool_context=tool_context
    )
    if not records:
        return (
            f"Error: No VMs found for scope '{scope_label}' in Migration Center "
            f"(or session artifacts). Verify the group name or import servers first."
        )

    gcs_prefix = _sanitize_export_prefix(export_prefix, group_id)
    if tool_context is not None and getattr(tool_context, "state", None) is not None:
        try:
            tool_context.state["last_export_prefix"] = gcs_prefix
        except Exception:
            pass
    xlsx_bytes = build_rvtools_xlsx_bytes(records)
    md_report = build_specs_snapshot_markdown(
        records, project_id, location, scope_label
    )
    pdf_bytes = build_specs_snapshot_pdf(records, project_id, location, scope_label)

    uploaded_uris: list[str] = []
    try:
        xlsx_uri = await _save_and_upload_artifact(
            "rvtools.xlsx",
            xlsx_bytes,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            gcs_prefix,
            tool_context,
            is_text=False,
        )
        uploaded_uris.append(
            f"- `rvtools.xlsx` ({len(records):,} VMs across 7 RVTools tabs: {', '.join(RVTOOLS_SHEETS)}): `{xlsx_uri}`"
        )

        md_uri = await _save_and_upload_artifact(
            "specs_snapshot.md",
            md_report.encode("utf-8"),
            "text/markdown",
            gcs_prefix,
            tool_context,
            is_text=True,
        )
        uploaded_uris.append(f"- `specs_snapshot.md` (Markdown Report): `{md_uri}`")

        pdf_uri = await _save_and_upload_artifact(
            "specs_snapshot.pdf",
            pdf_bytes,
            "application/pdf",
            gcs_prefix,
            tool_context,
            is_text=False,
        )
        uploaded_uris.append(f"- `specs_snapshot.pdf` (PDF Visual Report): `{pdf_uri}`")
    except Exception as e:
        return f"Error uploading RVTools export files to Cloud Storage: {e}"

    bucket_name = get_bucket_name()
    metrics = compute_specs_metrics(records)
    cpu = metrics["cpu"]
    mg = metrics["mem_gib"]
    mt = metrics["mem_tib"]
    ag = metrics["alloc_gib"]
    at = metrics["alloc_tib"]

    return (
        f"### RVTools XLSX & Specs Snapshot Export Complete\n"
        f"- **Scope**: {scope_label} (**{len(records):,} VMs**)\n"
        f"- **GCS Bucket**: `gs://{bucket_name}/{gcs_prefix}/`\n"
        f"- **Sheets Included**: `vInfo`, `vDisk`, `vPartition`, `vCPU`, `vMemory`, `vNetwork`, `vHost`\n"
        f"- **Compute**: {int(cpu['total']):,} vCPUs (Avg: {cpu['mean']:.2f}, Median: {cpu['median']:.1f}, Skew: {cpu['skew']:+.2f})\n"
        f"- **Memory**: {mg['total']:,.2f} GiB / {mt['total']:,.3f} TiB (Avg: {mg['mean']:,.2f} GiB, Median: {mg['median']:,.2f} GiB, Skew: {mg['skew']:+.2f})\n"
        f"- **Allocated Storage**: {ag['total']:,.2f} GiB / {at['total']:,.3f} TiB (Avg: {ag['mean']:,.2f} GiB, Median: {ag['median']:,.2f} GiB, Skew: {ag['skew']:+.2f})\n\n"
        f"#### Exported Files in Cloud Storage:\n" + "\n".join(uploaded_uris)
    )


async def export_specs_snapshot(
    group_id: str | None = None,
    export_prefix: str | None = None,
    upload_to_drive: bool | None = None,
    tool_context: ToolContext | None = None,
) -> str:
    """Generates and exports the high-level specs snapshot (specs_snapshot.md and specs_snapshot.pdf) with statistical metrics, graphs, and charts (total/avg/median/skew of CPU, memory, storage in GiB & TiB, Linux vs. Windows) to Cloud Storage and Google Drive.

    Args:
        group_id: Optional group ID or display name to filter VMs. Leave None or 'all' for all servers.
        export_prefix: Optional GCS folder prefix inside the project bucket.
        upload_to_drive: Whether to upload the generated reports to the authenticated user's Google Drive. Defaults to True (controlled by `AUTO_UPLOAD_TO_DRIVE`).
        tool_context: The ADK tool context.

    Returns:
        The full Markdown specs snapshot report, GCS URIs, and Google Drive links/status.
    """
    records, project_id, location, scope_label = await fetch_vm_records(
        group_id=group_id, tool_context=tool_context
    )
    if not records:
        return (
            f"Error: No VMs found for scope '{scope_label}' in Migration Center "
            f"(or session artifacts). Verify the group name or import servers first."
        )

    gcs_prefix = _sanitize_export_prefix(export_prefix, group_id)
    if tool_context is not None and getattr(tool_context, "state", None) is not None:
        try:
            tool_context.state["last_export_prefix"] = gcs_prefix
        except Exception:
            pass
    md_report = build_specs_snapshot_markdown(
        records, project_id, location, scope_label
    )
    pdf_bytes = build_specs_snapshot_pdf(records, project_id, location, scope_label)

    try:
        md_uri = await _save_and_upload_artifact(
            "specs_snapshot.md",
            md_report.encode("utf-8"),
            "text/markdown",
            gcs_prefix,
            tool_context,
            is_text=True,
        )
        pdf_uri = await _save_and_upload_artifact(
            "specs_snapshot.pdf",
            pdf_bytes,
            "application/pdf",
            gcs_prefix,
            tool_context,
            is_text=False,
        )
    except Exception as e:
        return f"Error uploading specs snapshot to Cloud Storage: {e}"

    drive_note = ""
    if is_auto_drive_upload_enabled(upload_to_drive):
        ok_pdf, link_pdf = try_upload_to_google_drive(
            pdf_bytes,
            f"{project_id}_specs_snapshot.pdf",
            mime_type="application/pdf",
            tool_context=tool_context,
        )
        ok_md, link_md = try_upload_to_google_drive(
            md_report.encode("utf-8"),
            f"{project_id}_specs_snapshot.md",
            mime_type="text/markdown",
            tool_context=tool_context,
        )
        if ok_pdf or ok_md:
            drive_note = (
                f"- **Google Drive (PDF)**: {link_pdf if ok_pdf else 'skipped'}\n"
                f"- **Google Drive (Markdown)**: {link_md if ok_md else 'skipped'}\n"
            )
        else:
            drive_note = f"- **Google Drive Status**: Skipped — {link_pdf}\n"

    return (
        f"### Specs Snapshot Exported to Cloud Storage\n"
        f"- **Markdown Report**: `{md_uri}`\n"
        f"- **PDF Visual Report**: `{pdf_uri}`\n"
        f"{drive_note}\n"
        f"{md_report}"
    )

