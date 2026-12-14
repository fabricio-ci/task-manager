#!/bin/sh
# GIT_ASKPASS das execucoes no modo servidor: o git pergunta usuario e senha do remote
# HTTPS e recebe o token do usuario em nome de quem a task roda (TM_GIT_TOKEN, posto no
# ambiente por app/users.py). GitLab e GitHub aceitam o token como senha.
case "$1" in
    Username*) echo "${TM_GIT_USER:-oauth2}" ;;
    *) echo "${TM_GIT_TOKEN}" ;;
esac
