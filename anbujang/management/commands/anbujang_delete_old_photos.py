from django.core.management.base import BaseCommand, CommandError

from anbujang import photos


class Command(BaseCommand):
    help = "오래된 카톡 사진 파일을 지운다. 대화 글과 답은 남는다."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=photos.KEEP_DAYS)
        parser.add_argument("--dry-run", action="store_true", help="몇 장인지만 본다")

    def handle(self, *args, days, dry_run, **options):
        if days < 1:
            raise CommandError("--days 는 1 이상이어야 합니다.")
        rows = photos.old(days)
        if dry_run:
            self.stdout.write(f"{days}일 지난 사진 {rows.count()}장 (지우지 않음)")
            return
        count = 0
        for photo in rows.iterator():
            photo.file.delete(save=False)
            photo.file = ""
            photo.save(update_fields=["file"])
            count += 1
        self.stdout.write(f"{days}일 지난 사진 {count}장을 지웠습니다.")
