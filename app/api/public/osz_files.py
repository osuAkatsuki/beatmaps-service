from fastapi import APIRouter
from fastapi import Response

from app.usecases import osz_files

router = APIRouter(tags=["(Public) osz Files"])


@router.get("/public/api/d/{beatmapset_id}")
async def download_beatmapset_osz(beatmapset_id: int) -> Response:
    beatmap_zip_data = await osz_files.fetch_beatmapset_osz_data(beatmapset_id)
    if beatmap_zip_data is not None:
        return Response(
            beatmap_zip_data,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f"attachment; filename={beatmapset_id}.osz",
            },
        )

    return Response(status_code=404)
