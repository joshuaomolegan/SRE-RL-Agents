# Disposable VM for running incident environments on AWS.
# Opens SSH only, and only from var.allowed_cidr. Everything else is reached
# through SSH (port forwards), so the API, Prometheus and the kind API server
# are never exposed publicly.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = { source = "hashicorp/aws", version = "= 6.75.0" }
  }
}

variable "region" {
  type    = string
  default = "eu-west-2"
}
variable "instance_type" {
  # 4 vCPU / 16 GiB. Incident 1 needs ~2 CPU / 3 GiB; the headroom is for
  # incidents 2-3 (multi-node kind, API server load).
  type    = string
  default = "m7i.xlarge"
}
variable "disk_gib" {
  type    = number
  default = 60
}
variable "allowed_cidr" {
  description = "Your public IP as a /32, e.g. 203.0.113.7/32"
  type        = string
}
variable "ssh_public_key_path" {
  type    = string
  default = "~/.ssh/id_ed25519.pub"
}
variable "name" {
  type    = string
  default = "sre-lab"
}

provider "aws" {
  region = var.region
  default_tags { tags = { project = "sre-lab", disposable = "true" } }
}

data "aws_ami" "ubuntu" {
  most_recent = true
  owners      = ["099720108477"] # Canonical
  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]
  }
}

resource "aws_key_pair" "this" {
  key_name   = var.name
  public_key = file(pathexpand(var.ssh_public_key_path))
}

resource "aws_security_group" "this" {
  name        = var.name
  description = "SSH from the operator only"
  ingress {
    description = "ssh"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = [var.allowed_cidr]
  }
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_instance" "this" {
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.instance_type
  key_name               = aws_key_pair.this.key_name
  vpc_security_group_ids = [aws_security_group.this.id]
  user_data              = file("${path.module}/../../cloud-init.yaml")
  metadata_options {
    http_tokens = "required" # IMDSv2 only
  }
  root_block_device {
    volume_size = var.disk_gib
    volume_type = "gp3"
  }
  tags = { Name = var.name }
}

output "ssh_host" {
  value = aws_instance.this.public_ip
}
output "ssh_user" {
  value = "ubuntu"
}
