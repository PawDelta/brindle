# Automatic desktop release candidates

1. Create a dedicated GitHub App with repository **Contents: Read and write**.
   Install it on this repository only.
2. Set the Actions variables `DESKTOP_RC_APP_ID` to the numeric App ID and
   `DESKTOP_RC_APP_SLUG` to its slug. The App release workflow identifies the
   tag push sender as `${slug}[bot]`. In **Settings › Environments**, create
   `desktop-rc-tagger`. Under **Deployment branches and tags**, allow only
   the branch `main`. Store the private key as the environment secret
   `DESKTOP_RC_APP_PRIVATE_KEY`. If the key was stored as a repository secret,
   remove that copy when moving it into the environment.
3. If tag creation is restricted, allow this App to create `app-v*-rc.*` tags
   in the tag ruleset. Keep stable tags under the existing release controls.
4. Update the existing desktop release AWS stack with
   [`deploy/aws/desktop-release.json`](../../deploy/aws/desktop-release.json)
   before using the shared publisher. Its production role needs to read back
   and verify uploaded objects and look up keys in the desktop downloads prefix.

Land a coordinated version bump such as `python scripts/bump_version.py 1.2.3-rc.1`
on `main`. The automatic workflow waits for successful main push runs of CI
and App at the exact commit, then pushes the annotated tag
`app-v1.2.3-rc.1`. Land the bump as a main push tip. An existing annotated tag
for that commit is kept. If the tag already points elsewhere, use a new RC
version. Stable version bumps leave tag creation manual.
