"""Yedekli işleme sunucusu (aktif/yedek, otomatik failover).

Asıl kod ``iha/sunucu.py`` içinde. İki ayrı terminalde çalıştırın:

    python server.py --id sunucu-1
    python server.py --id sunucu-2
"""

from iha.sunucu import main

if __name__ == "__main__":
    main()
