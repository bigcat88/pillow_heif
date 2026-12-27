import os
from concurrent.futures import ThreadPoolExecutor
from hashlib import pbkdf2_hmac
from io import SEEK_END, BytesIO
from itertools import count
from time import perf_counter, process_time
from unittest import mock

import pytest
from helpers import create_heif, hevc_enc
from PIL import Image

from pillow_heif import (
    from_pillow,
    open_heif,
    options,
    read_heif,
    register_heif_opener,
)

os.chdir(os.path.dirname(os.path.abspath(__file__)))


@pytest.mark.skipif(not hevc_enc(), reason="No HEVC encoder.")
@pytest.mark.parametrize("register_opener", (register_heif_opener,))
def test_options_change_from_plugin_registering(register_opener):
    try:
        register_opener(
            thumbnails=False,
            quality=69,
            save_to_12bit=True,
            decode_threads=3,
            depth_images=False,
            aux_images=False,
            save_nclx_profile=False,
            preferred_encoder={"HEIF": "id1", "AVIF": ""},
            preferred_decoder={"HEIF": "id3", "AVIF": ""},
            grid_tile_size=512,
        )
        assert not options.THUMBNAILS
        assert options.QUALITY == 69
        assert options.SAVE_HDR_TO_12_BIT
        assert options.DECODE_THREADS == 3
        assert options.DEPTH_IMAGES is False
        assert options.AUX_IMAGES is False
        assert options.SAVE_NCLX_PROFILE is False
        assert options.PREFERRED_ENCODER == {"HEIF": "id1", "AVIF": ""}
        assert options.PREFERRED_DECODER == {"HEIF": "id3", "AVIF": ""}
        assert options.GRID_TILE_SIZE == 512
    finally:
        options.THUMBNAILS = True
        options.QUALITY = None
        options.SAVE_HDR_TO_12_BIT = False
        options.DECODE_THREADS = 4
        options.DEPTH_IMAGES = True
        options.AUX_IMAGES = True
        options.SAVE_NCLX_PROFILE = True
        options.PREFERRED_ENCODER = {"HEIF": "", "AVIF": ""}
        options.PREFERRED_DECODER = {"HEIF": "", "AVIF": ""}
        options.GRID_TILE_SIZE = 0


def test_preferred_decoder_too_long():
    register_heif_opener()
    try:
        options.PREFERRED_DECODER["HEIF"] = "d" * 63
        heif_file = open_heif("images/heif/zPug_3.heic")
        with pytest.raises(RuntimeError, match="No decoder with that ID found"):
            heif_file[0].load()
        for decoder_id in ("d" * 64, "é" * 32):  # the limit is in bytes of UTF-8
            options.PREFERRED_DECODER["HEIF"] = decoder_id
            with mock.patch("_pillow_heif.load_file", side_effect=AssertionError("the file was parsed")):
                with pytest.raises(ValueError, match="decoder ID is longer than 63 bytes"):
                    open_heif("images/heif/zPug_3.heic")
                with pytest.raises(ValueError, match="decoder ID is longer than 63 bytes"):
                    Image.open("images/heif/zPug_3.heic")
    finally:
        options.PREFERRED_DECODER = {"HEIF": "", "AVIF": ""}


@pytest.mark.skipif(not hevc_enc(), reason="No HEVC encoder.")
def test_thumbnails_option():
    heif_buf = create_heif((128, 128), [64])
    try:
        heif_file = open_heif(heif_buf)
        assert heif_file.info["thumbnails"]
        # disabling thumbnails and checking them not to be present
        options.THUMBNAILS = False
        heif_file = open_heif(heif_buf)
        assert not heif_file.info["thumbnails"]
    finally:
        options.THUMBNAILS = True


@pytest.mark.skipif(not hevc_enc(), reason="No HEVC encoder.")
@pytest.mark.parametrize("save_format", ("HEIF",))
def test_quality_option(save_format):
    try:
        image = from_pillow(Image.linear_gradient(mode="L"))
        options.QUALITY = 10
        out_buf_1_q10 = BytesIO()
        image.save(out_buf_1_q10, format=save_format)
        options.QUALITY = 30
        # passing manual `quality` has higher priority then one in `options`
        out_buf_2_q10 = BytesIO()
        image.save(out_buf_2_q10, quality=10, format=save_format)
        assert out_buf_1_q10.seek(0, SEEK_END) == out_buf_2_q10.seek(0, SEEK_END)
        # image with quality 30% must have bigger size then 10%
        out_buf_3_q30 = BytesIO()
        image.save(out_buf_3_q30, format=save_format)
        assert out_buf_1_q10.seek(0, SEEK_END) < out_buf_3_q30.seek(0, SEEK_END)
    finally:
        options.QUALITY = None


@pytest.mark.skipif(os.cpu_count() < 2, reason="Requires at least a processor with two cores.")
@pytest.mark.skipif(os.getenv("TEST_DECODE_THREADS", "1") == "0", reason="TEST_DECODE_THREADS set to `0`")
def test_decode_threads():
    def cores_used(func, *args):
        elapsed_time, cpu_time = perf_counter(), process_time()
        func(*args)
        return (process_time() - cpu_time) / (perf_counter() - elapsed_time)

    def decode(threads):
        options.DECODE_THREADS = threads
        # not all images can be decoded using more than one thread
        read_heif("images/heif_other/arrow.heic", convert_hdr_to_8bit=False)

    def two_threads_without_heif():
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda salt: pbkdf2_hmac("sha512", b"", salt, 300_000), (b"1", b"2")))

    # One thread can not use more than one core, no matter how busy the machine is, so it is safe to try again.
    # The limit is higher than 1, as the CPU time is not precise on Windows.
    limit = 1.25
    one_thread = two_threads = times_two_cores_free = 0
    stop_time = perf_counter() + 30
    try:
        for attempt in count(1):
            one_thread = max(one_thread, cores_used(decode, 1))
            two_threads = max(two_threads, cores_used(decode, 2))
            if two_threads > limit:
                if attempt >= 5:
                    break
            else:
                times_two_cores_free += cores_used(two_threads_without_heif) > 1.85
                if attempt >= 10 and times_two_cores_free >= 3:
                    break
            if perf_counter() > stop_time:
                pytest.skip("Not enough free processor cores.")
        assert one_thread < limit < two_threads
    finally:
        options.DECODE_THREADS = 4


def test_plugin_register_unknown_option():
    with pytest.warns(UserWarning, match="Unknown option: unknown_option"):
        register_heif_opener(unknown_option=12345)


@mock.patch("pillow_heif.options.DEPTH_IMAGES", False)
def test_depth_option():
    register_heif_opener()
    im = open_heif("images/heif_other/pug.heic")
    assert not im.info["depth_images"]
    im = Image.open("images/heif_other/pug.heic")
    assert not im.info["depth_images"]
