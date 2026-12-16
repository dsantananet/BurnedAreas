"""Sentinel inputs shared by daily detection and raster replay."""
SOURCE = "COPERNICUS/S2_SR_HARMONIZED"
ROI = [-9.5, 36.9, -6.1, 42.1]


def clear(image):
    qa = image.select("QA60")
    mask = qa.bitwiseAnd(1 << 10).eq(0).And(qa.bitwiseAnd(1 << 11).eq(0))
    return image.updateMask(mask).divide(10000).copyProperties(image, ["system:time_start"])


def source_collection(ee, roi):
    return ee.ImageCollection(SOURCE).filterBounds(roi)


def dnbr(pre, post):
    before = pre.map(clear).median().normalizedDifference(["B8","B12"])
    after = post.map(clear).median().normalizedDifference(["B8","B12"])
    return before.subtract(after)
