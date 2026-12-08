from io import BytesIO

from services.media import MediaService


def sample_frames(media: MediaService, path: str) -> list[dict]:
    import av

    file = media.local_video(path)
    info = media._video_info(file)
    samples = []
    total = 0
    try:
        with av.open(str(file)) as video:
            stream = video.streams.video[0]
            if stream.time_base is None:
                raise ValueError("Video timestamps are unavailable.")
            start = stream.start_time or 0
            for index in range(6):
                target = max(0, info["duration"] - 0.1) * index / 5
                video.seek(
                    start + int(target / stream.time_base), stream=stream, backward=True
                )
                for frame in video.decode(stream):
                    if frame.pts is None:
                        continue
                    timestamp = float((frame.pts - start) * stream.time_base)
                    if timestamp + 0.001 < target:
                        continue
                    scale = min(1, 640 / max(frame.width, frame.height))
                    width = max(2, int(frame.width * scale) // 2 * 2)
                    height = max(2, int(frame.height * scale) // 2 * 2)
                    buffer = BytesIO()
                    with av.open(buffer, "w", format="mjpeg") as output:
                        jpeg = output.add_stream("mjpeg", rate=1)
                        assert isinstance(jpeg, av.VideoStream)
                        jpeg.width, jpeg.height = width, height
                        jpeg.pix_fmt = "yuvj420p"
                        image = frame.reformat(
                            width=width, height=height, format="yuvj420p"
                        )
                        image.pts = None
                        for packet in jpeg.encode(image):
                            output.mux(packet)
                        for packet in jpeg.encode():
                            output.mux(packet)
                    data = buffer.getvalue()
                    total += len(data)
                    if len(data) > 250_000 or total > 1_500_000:
                        raise ValueError(
                            "Sampled images exceed the response size limit."
                        )
                    samples.append({"seconds": round(timestamp, 3), "data": data})
                    break
        if not samples:
            raise ValueError("No timestamped video frames could be decoded.")
        return samples
    except ValueError:
        raise
    except Exception:
        raise ValueError("Could not extract sampled frames from this video.") from None
