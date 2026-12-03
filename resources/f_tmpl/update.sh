#! /bin/sh

#https://cloud.google.com/sdk/gcloud/reference/run/services/update#--max-instances
# optional $4 cpu and $5 memory (FGCS 2026, PRCP); with 3 arguments the command is the 2025 one
gcloud run services update $fname \
--concurrency=$1 \
--project=$project \
--region=$region \
--max-instances=$2 \
--min-instances=$3 ${4:+--cpu=$4} ${5:+--memory=$5}
