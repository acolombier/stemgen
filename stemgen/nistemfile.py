import click

import tagpy
import tagpy.id3v2
import tagpy.ogg.flac
import tagpy.mp4
import logging
import subprocess
import tempfile
from pathlib import Path
import stembox
import torch

from .constant import CHUNK_SIZE, Codec

logger = logging.getLogger(__file__)

SUPPORTED_TAGS = [
    "title",
    "artist",
    "album",
    "comment",
    "genre",
    "year",
    "track",
]


def _extract_cover(file_ref: tagpy.FileRef) -> tagpy.mp4.CoverArt:
    tag = file_ref.tag()
    f = file_ref.file()
    covers = []
    if hasattr(tag, "covers"):
        covers = tag.covers
    elif hasattr(tag, "pictureList"):
        covers = tag.pictureList()
    elif hasattr(f, "pictureList"):
        covers = f.pictureList()
    elif hasattr(f, "ID3v2Tag") and f.ID3v2Tag():
        covers = [
            a
            for a in f.ID3v2Tag().frameList()
            if isinstance(a, tagpy.id3v2.AttachedPictureFrame)
        ]
    if covers:
        cover = covers[0]
        fmt = tagpy.mp4.CoverArtFormats.Unknown
        if isinstance(cover, tagpy.mp4.CoverArt):
            return cover
        data = None
        if isinstance(cover, tagpy.ogg.flac.Picture):
            data = cover.data()
        else:
            data = cover.picture()
        mime = cover.mimeType().lower().strip()
        match mime:
            case "image/jpeg":
                fmt = tagpy.mp4.CoverArtFormats.JPEG
            case "image/png":
                fmt = tagpy.mp4.CoverArtFormats.PNG
            case "image/bmp":
                fmt = tagpy.mp4.CoverArtFormats.BMP
            case "image/gif":
                fmt = tagpy.mp4.CoverArtFormats.GIF
            case _:
                fmt = tagpy.mp4.CoverArtFormats.Unknown
        return tagpy.mp4.CoverArt(fmt, data)


class NIStemFile:
    STEM_DEFAULT_LABEL = [
        "drums",
        "bass",
        "other",
        "vocals",
    ]
    STEM_DEFAULT_COLOR = [
        "#009E73",
        "#D55E00",
        "#CC79A7",
        "#56B4E9",
    ]

    def __init__(
        self, path, codec: Codec, input_sample_rate: int, output_sample_rate: int
    ):
        self.__path = path
        self.__codec = codec
        self.__input_sample_rate = input_sample_rate
        self.__output_sample_rate = output_sample_rate

    def __write_tensor_in_chunks(self, path, tensor, progress):
        cursor = 0
        with open(path, "wb") as f:
            while cursor < tensor.shape[0]:
                chunk = torch.index_select(
                    tensor,
                    0,
                    torch.arange(cursor, min(tensor.shape[0], cursor + CHUNK_SIZE)),
                )
                f.write(
                    chunk.detach()
                    .cpu()
                    .to(torch.float32)
                    .contiguous()
                    .numpy()
                    .astype("<f4")
                    .tobytes()
                )
                cursor += chunk.shape[0]
                progress.update(chunk.shape[0])

    def write(self, original, stems):
        sample_count = original.shape[1] + sum([t.shape[1] for t in stems.values()])

        # torchaudio >= 2.9 removed torchaudio.io.StreamWriter, so mux the five
        # stereo streams through the ffmpeg CLI instead of torchaudio's writer.
        streams = [None] * 5
        streams[0] = torch.stack((original[0], original[1]), dim=1)
        for key, tensor in stems.items():
            idx = self.STEM_DEFAULT_LABEL.index(key) + 1
            streams[idx] = torch.stack((tensor[0], tensor[1]), dim=1)

        with tempfile.TemporaryDirectory(prefix="stemgen-") as tmpdir:
            inputs = []
            with click.progressbar(
                length=sample_count, show_percent=True, label="Saving stems"
            ) as progress:
                for idx, tensor in enumerate(streams):
                    stream_path = str(Path(tmpdir) / f"stream{idx}.f32")
                    self.__write_tensor_in_chunks(stream_path, tensor, progress)
                    inputs.append(stream_path)
                progress.finish()

            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
            for stream_path in inputs:
                cmd.extend(
                    [
                        "-f",
                        "f32le",
                        "-ar",
                        str(self.__input_sample_rate),
                        "-ac",
                        "2",
                        "-i",
                        stream_path,
                    ]
                )
            for idx in range(len(inputs)):
                cmd.extend(["-map", f"{idx}:a"])
            cmd.extend(
                [
                    "-c:a",
                    self.__codec.encoder_name,
                    "-ar",
                    str(self.__output_sample_rate),
                    "-ac",
                    "2",
                ]
            )
            if self.__codec == Codec.FLAC:
                # Enable flac muxing in mp4
                cmd.extend(["-strict", "-2"])
            elif self.__codec != Codec.ALAC:
                cmd.extend(["-b:a", "256000"])
            if self.__codec == Codec.OPUS:
                cmd.extend(["-strict", "-2"])
            cmd.append(str(self.__path))
            subprocess.run(cmd, check=True)

    def update_metadata(self, src, **stem_metadata):
        # FIXME generating metadata atom after the file tags
        with stembox.Stem(self.__path) as f:
            f.stems = [
                dict(
                    color=stem_metadata.get(
                        f"stem_{i+1}_color",
                    )
                    or self.STEM_DEFAULT_COLOR[i],
                    name=stem_metadata.get(f"stem_{i+1}_label")
                    or self.STEM_DEFAULT_LABEL[i].title(),
                )
                for i in range(4)
            ]

        if not src:
            return

        try:
            src = tagpy.FileRef(src)
        except ValueError as e:
            logger.warn("Unable to read source tags for %s: %s", src, e)
        else:
            src = tagpy.FileRef(src)
            dst = tagpy.FileRef(self.__path)

            src_tag = src.tag()
            dst_tag = dst.tag()
            for tag in SUPPORTED_TAGS:
                setattr(dst_tag, tag, getattr(src_tag, tag))

            cover = _extract_cover(src)
            if cover:
                c = tagpy.mp4.CoverArtList()
                c.append(cover)
                dst_tag.covers = c
            dst.save()
