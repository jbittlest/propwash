FROM mcr.microsoft.com/devcontainers/python:1-3.12-bookworm

# The image's Yarn apt source fails signature checks (NO_PUBKEY), which fails every
# `apt-get update`, including the one in the sshd feature: the codespace then comes up as a
# bare recovery container. propwash doesn't use Yarn.
RUN grep -l yarnpkg /etc/apt/sources.list.d/* 2>/dev/null | xargs -r rm -f
