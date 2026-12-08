#!/usr/bin/env python3
"""Provision the AWS side of the self-hosted LiveKit SIP stack.

Creates (idempotently):
  * EC2 key pair + local private key
  * security group: 22/tcp (admin), 80/tcp (ACME), 5061/tcp + 10000-10020/udp (Meta)
  * IAM role/instance profile with S3 PutObject on the recording bucket
  * Ubuntu 24.04 instance (t3.medium by default) with Docker preinstalled
  * Elastic IP, associated with the instance

Usage:
    ~/.local/bin/aws configure           # once
    .venv/bin/python deploy/aws/provision.py

Outputs deploy/aws/state.json with the instance id, public IP and key path.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError

ROOT = Path(__file__).resolve().parents[2]
AWS_DIR = ROOT / "deploy" / "aws"
DEFAULT_NAME = "voice-agent-sip"
DEFAULT_REGION = "ap-southeast-2"
DEFAULT_TYPE = "t3.medium"
UBUNTU_SSM = (
    "/aws/service/canonical/ubuntu/server/24.04/stable/current/"
    "amd64/hvm/ebs-gp3/ami-id"
)


def note(msg: str) -> None:
    print(f"==> {msg}", flush=True)


def public_ip() -> str:
    try:
        return urllib.request.urlopen(
            "https://checkip.amazonaws.com", timeout=8
        ).read().decode().strip()
    except Exception:  # noqa: BLE001
        return ""


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    path = ROOT / ".env"
    if not path.exists():
        return env
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def resolve_ami(ec2, region: str) -> str:
    try:
        ssm = boto3.client("ssm", region_name=region)
        return ssm.get_parameter(Name=UBUNTU_SSM)["Parameter"]["Value"]
    except Exception:  # noqa: BLE001
        images = ec2.describe_images(
            Owners=["099720109477"],
            Filters=[
                {"Name": "name", "Values": ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]},
                {"Name": "state", "Values": ["available"]},
                {"Name": "architecture", "Values": ["x86_64"]},
            ],
        )["Images"]
        images.sort(key=lambda i: i["CreationDate"], reverse=True)
        if not images:
            raise SystemExit("could not resolve an Ubuntu 24.04 AMI")
        return images[0]["ImageId"]


def default_subnet(ec2) -> str:
    vpcs = ec2.describe_vpcs(Filters=[{"Name": "is-default", "Values": ["true"]}])["Vpcs"]
    if not vpcs:
        raise SystemExit(
            "no default VPC found; create one or pass --subnet-id explicitly"
        )
    subnets = ec2.describe_subnets(
        Filters=[
            {"Name": "vpc-id", "Values": [vpcs[0]["VpcId"]]},
            {"Name": "default-for-az", "Values": ["true"]},
        ]
    )["Subnets"]
    if not subnets:
        raise SystemExit("default VPC has no default subnet")
    return subnets[0]["SubnetId"]


def ensure_key_pair(ec2, name: str, key_path: Path) -> None:
    exists = bool(
        ec2.describe_key_pairs(Filters=[{"Name": "key-name", "Values": [name]}])["KeyPairs"]
    )
    if key_path.exists():
        note(f"using existing private key {key_path}")
        return
    if exists:
        raise SystemExit(
            f"AWS already has key pair {name} but {key_path} is missing; "
            "the private key cannot be downloaded again. Set KEY_NAME to a new name."
        )
    note(f"creating key pair {name}")
    material = ec2.create_key_pair(KeyName=name)["KeyMaterial"]
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_text(material)
    key_path.chmod(0o600)


def ensure_security_group(ec2, name: str, admin_cidr: str) -> str:
    found = ec2.describe_security_groups(
        Filters=[{"Name": "group-name", "Values": [name]}]
    )["SecurityGroups"]
    if found:
        sg_id = found[0]["GroupId"]
        note(f"reusing security group {sg_id}")
    else:
        note(f"creating security group {name}")
        sg_id = ec2.create_security_group(
            GroupName=name,
            Description="LiveKit SIP voice agent (Meta WhatsApp calling)",
        )["GroupId"]

    rules = [
        ("tcp", 22, 22, admin_cidr, "admin ssh"),
        ("tcp", 80, 80, "0.0.0.0/0", "letsencrypt http-01"),
        ("tcp", 5061, 5061, "0.0.0.0/0", "meta sip tls"),
        ("udp", 10000, 10020, "0.0.0.0/0", "srtp media"),
    ]
    for proto, lo, hi, cidr, label in rules:
        try:
            ec2.authorize_security_group_ingress(
                GroupId=sg_id,
                IpPermissions=[
                    {
                        "IpProtocol": proto,
                        "FromPort": lo,
                        "ToPort": hi,
                        "IpRanges": [{"CidrIp": cidr, "Description": label}],
                    }
                ],
            )
            note(f"opened {proto} {lo}-{hi} from {cidr} ({label})")
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvalidPermission.Duplicate":
                raise
    return sg_id


def ensure_iam(iam, name: str, bucket: str, prefix: str) -> str:
    role_name = f"{name}-role"
    profile_name = f"{name}-profile"
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "ec2.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    try:
        iam.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=json.dumps(trust),
            Description="LiveKit SIP voice agent EC2 role",
        )
        note(f"created IAM role {role_name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "EntityAlreadyExists":
            raise
        note(f"reusing IAM role {role_name}")

    policy = json.loads((ROOT / "deploy" / "iam" / "s3-recording-policy.json").read_text())
    raw = json.dumps(policy).replace("__BUCKET__", bucket).replace("__PREFIX__", prefix)
    iam.put_role_policy(
        RoleName=role_name,
        PolicyName="s3-recordings",
        PolicyDocument=raw,
    )

    try:
        iam.create_instance_profile(InstanceProfileName=profile_name)
        note(f"created instance profile {profile_name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "EntityAlreadyExists":
            raise
        note(f"reusing instance profile {profile_name}")

    try:
        iam.add_role_to_instance_profile(
            InstanceProfileName=profile_name, RoleName=role_name
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "LimitExceeded":
            raise

    # IAM is eventually consistent; wait until the profile reports the role.
    for _ in range(20):
        prof = iam.get_instance_profile(InstanceProfileName=profile_name)["InstanceProfile"]
        if any(r["RoleName"] == role_name for r in prof.get("Roles", [])):
            return profile_name
        time.sleep(1.5)
    raise SystemExit(f"instance profile {profile_name} did not expose role {role_name}")


def find_instance(ec2, name: str) -> dict | None:
    res = ec2.describe_instances(
        Filters=[
            {"Name": "tag:Name", "Values": [name]},
            {"Name": "instance-state-name", "Values": ["pending", "running", "stopped"]},
        ]
    )
    for reservation in res["Reservations"]:
        for inst in reservation["Instances"]:
            return inst
    return None


def ensure_eip(ec2, name: str, instance_id: str) -> str:
    found = ec2.describe_addresses(
        Filters=[{"Name": "tag:Name", "Values": [name]}]
    )["Addresses"]
    if found:
        addr = found[0]
        note(f"reusing Elastic IP {addr['PublicIp']}")
    else:
        addr = ec2.allocate_address(Domain="vpc")
        ec2.create_tags(
            Resources=[addr["AllocationId"]], Tags=[{"Key": "Name", "Value": name}]
        )
        note(f"allocated Elastic IP {addr['PublicIp']}")

    if addr.get("InstanceId") != instance_id:
        kwargs = {"AllocationId": addr["AllocationId"]}
        if addr.get("AssociationId"):
            ec2.disassociate_address(AssociationId=addr["AssociationId"])
        ec2.associate_address(InstanceId=instance_id, **kwargs)
        note(f"associated {addr['PublicIp']} with {instance_id}")
    return addr["PublicIp"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--region", default=os.getenv("REGION", DEFAULT_REGION))
    parser.add_argument("--name", default=os.getenv("NAME", DEFAULT_NAME))
    parser.add_argument("--instance-type", default=os.getenv("INSTANCE_TYPE", DEFAULT_TYPE))
    parser.add_argument("--key-name", default=os.getenv("KEY_NAME", DEFAULT_NAME))
    parser.add_argument("--admin-cidr", default=os.getenv("ADMIN_CIDR", ""))
    parser.add_argument("--volume-gb", type=int, default=30)
    args = parser.parse_args()

    session = boto3.session.Session(region_name=args.region)
    ec2 = session.client("ec2")
    iam = session.client("iam")

    try:
        who = session.client("sts").get_caller_identity()
    except (BotoCoreError, ClientError) as exc:
        print(f"AWS credentials are not usable: {exc}", file=sys.stderr)
        print("Run: ~/.local/bin/aws configure", file=sys.stderr)
        return 2

    admin_cidr = args.admin_cidr
    if not admin_cidr:
        ip = public_ip()
        admin_cidr = f"{ip}/32" if ip else ""
    if not admin_cidr:
        print("could not detect your public IP; pass --admin-cidr", file=sys.stderr)
        return 2

    env = load_env()
    bucket = env.get("S3_BUCKET", "unque-voice-recording-dev")
    prefix = env.get("S3_PREFIX", "voice-recordings/").lstrip("/")
    if prefix and not prefix.endswith("/"):
        prefix += "/"

    note(f"account {who['Account']} region {args.region} name {args.name}")
    note(f"ssh admin cidr {admin_cidr}, recordings s3://{bucket}/{prefix}")

    key_path = AWS_DIR / f"{args.key_name}.pem"
    ensure_key_pair(ec2, args.key_name, key_path)
    sg_id = ensure_security_group(ec2, args.name, admin_cidr)
    profile = ensure_iam(iam, args.name, bucket, prefix)

    inst = find_instance(ec2, args.name)
    if inst:
        instance_id = inst["InstanceId"]
        note(f"reusing instance {instance_id} ({inst['State']['Name']})")
        if inst["State"]["Name"] == "stopped":
            ec2.start_instances(InstanceIds=[instance_id])
    else:
        ami = resolve_ami(ec2, args.region)
        root_device = ec2.describe_images(ImageIds=[ami])["Images"][0]["RootDeviceName"]
        subnet = default_subnet(ec2)
        user_data = base64.b64encode(
            (AWS_DIR / "cloud-init.yaml").read_bytes()
        ).decode()
        note(f"launching {args.instance_type} from {ami} in {subnet}")
        run_kwargs = dict(
            ImageId=ami,
            InstanceType=args.instance_type,
            KeyName=args.key_name,
            SecurityGroupIds=[sg_id],
            SubnetId=subnet,
            MinCount=1,
            MaxCount=1,
            UserData=user_data,
            BlockDeviceMappings=[
                {
                    "DeviceName": root_device,
                    "Ebs": {
                        "VolumeSize": args.volume_gb,
                        "VolumeType": "gp3",
                        "DeleteOnTermination": True,
                    },
                }
            ],
            MetadataOptions={"HttpTokens": "required", "HttpEndpoint": "enabled"},
            TagSpecifications=[
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": "Name", "Value": args.name},
                        {"Key": "Project", "Value": "livekit-sip-voice-agent"},
                    ],
                }
            ],
        )
        # The instance profile can take a few seconds to become visible.
        last: Exception | None = None
        for attempt in range(12):
            try:
                inst = ec2.run_instances(
                    **run_kwargs, IamInstanceProfile={"Name": profile}
                )["Instances"][0]
                break
            except ClientError as exc:
                last = exc
                if "instance profile" not in str(exc).lower():
                    raise
                note(f"waiting for IAM instance profile (attempt {attempt + 1})")
                time.sleep(5)
        else:
            raise SystemExit(f"could not launch instance: {last}")
        instance_id = inst["InstanceId"]
        note(f"launched {instance_id}")

    note("waiting for the instance to be running")
    ec2.get_waiter("instance_running").wait(InstanceIds=[instance_id])
    eip = ensure_eip(ec2, args.name, instance_id)

    state = {
        "region": args.region,
        "name": args.name,
        "instance_id": instance_id,
        "public_ip": eip,
        "key_path": str(key_path),
        "security_group": sg_id,
        "s3_bucket": bucket,
    }
    AWS_DIR.mkdir(parents=True, exist_ok=True)
    (AWS_DIR / "state.json").write_text(json.dumps(state, indent=2))

    print()
    print(f"instance : {instance_id} ({args.instance_type}, {args.region})")
    print(f"public ip: {eip}")
    print(f"ssh      : ssh -i {key_path} ubuntu@{eip}")
    print(f"state    : {AWS_DIR / 'state.json'}")
    print()
    print("next     : .venv/bin/python deploy/aws/deploy.sh")
    return 0


if __name__ == "__main__":
    sys.exit(main())
