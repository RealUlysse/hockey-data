"""Base scraper class."""

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from rich.console import Console

console = Console()


class BaseScraper(ABC):
    """Base class for scrapers."""
    
    def __init__(self):
        self.console = console
    
    @abstractmethod
    def scrape(self, **kwargs) -> Any:
        """Scrape data."""
        pass
    
    def save_data(self, data: Any, filename: str):
        """Save scraped data to JSON."""
        import json
        from hockey_data import config
        from datetime import datetime
        
        filepath = config.EXPORTS_DIR / f"{filename}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        
        with open(filepath, 'w') as f:
            json.dump(data, f, indent=2, default=str)
        
        self.console.print(f"[green]✓ Saved data to {filepath}[/green]")
        return filepath
    
    def save_html(self, html: str, filename: str):
        """Save raw HTML for exploration."""
        from hockey_data import config
        from datetime import datetime
        
        filepath = config.EXPORTS_DIR / f"{filename}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.html"
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(html)
        self.console.print(f"[green]✓ Saved HTML to {filepath}[/green]")
        return filepath
