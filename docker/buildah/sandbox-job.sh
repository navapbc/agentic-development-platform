#!/bin/sh
# The entrypoint of a builder pod claimed from a builder warm pool. It downloads the job archive at
# JOB_URL, unpacks each staged directory where the worker's copy_in named it, runs run.sh, and
# uploads its exit code, stdout, stderr, and the files each declared output lists to RESULT_URL.
# With RESULT_KMS_KEY_ID set, the upload sends the encryption headers RESULT_URL signs, so the
# result is encrypted with the tenant's own key.
# The pod exits non-zero only when the job or its result could not be transferred, so the
# script's own exit code reaches the worker through the result.
set -u
fail() {
    echo "sandbox-job: $*" >&2
    exit 1
}
: "${JOB_URL:?}" "${RESULT_URL:?}"
tab="$(printf '\t')"
work="$(mktemp -d)"
curl -fsS --retry 3 -o "${work}/job.tar" "${JOB_URL}" || fail "could not download the job"
mkdir "${work}/job" "${work}/result"
tar -xf "${work}/job.tar" -C "${work}/job" || fail "could not unpack the job"
rm -f "${work}/job.tar"
while IFS="${tab}" read -r index dest; do
    mkdir -p "${dest}" \
        && tar -xmf "${work}/job/inputs/${index}.tar" --no-same-owner -C "${dest}" \
        || fail "could not unpack input ${index} into ${dest}"
done <"${work}/job/inputs.list"
rm -rf "${work}/job/inputs"
sh "${work}/job/run.sh" </dev/null >"${work}/result/stdout" 2>"${work}/result/stderr"
echo "$?" >"${work}/result/exit"
while IFS="${tab}" read -r index source manifest; do
    if [ -f "${manifest}" ]; then
        # A file the script deleted stays in its manifest and has nothing to copy back.
        present="${work}/present-${index}"
        (cd "${source}" && while IFS= read -r name; do
            if [ -e "${name}" ]; then printf '%s\n' "${name}"; fi
        done <"${manifest}") >"${present}"
        tar -cf "${work}/result/output-${index}.tar" -C "${source}" -T "${present}" \
            || fail "could not collect output ${index}"
    fi
done <"${work}/job/outputs.list"
tar -cf "${work}/result.tar" -C "${work}/result" . || fail "could not pack the result"
set --
if [ -n "${RESULT_KMS_KEY_ID:-}" ]; then
    set -- -H "x-amz-server-side-encryption: aws:kms" \
        -H "x-amz-server-side-encryption-aws-kms-key-id: ${RESULT_KMS_KEY_ID}"
fi
curl -fsS --retry 3 "$@" -X PUT --upload-file "${work}/result.tar" "${RESULT_URL}" \
    || fail "could not upload the result"
