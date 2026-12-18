# Daily products and NAS delivery

The scientific job validates paired perimeter/severity identities, acquisition
windows, finite WGS84 geometry, counts and file hashes before uploading the
private `burned-areas-RUN_ID` artifact. `delivery_manifest.json` identifies the
source run and the exact files. A consumer must verify the hashes and scientific
status before promoting a release; failed retrieval or validation retains its
last valid release.

Google Drive delivery is a separate optional compatibility job. An expired
Drive OAuth token remains a visible delivery failure and summary warning; it
does not invalidate the independently checked scientific products. This change
does not refresh or replace any OAuth credential, nor demonstrate that the NAS
has collected or published an artifact.

For `no_post_images` or `no_pre_images`, empty features indicate missing
observations, not absence of burned areas. Daily Sentinel-2 candidates selected
by dNBR > 0.27 remain distinct from MODIS and from full-perimeter severity.
