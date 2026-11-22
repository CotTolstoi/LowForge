import tempfile
import unittest
from pathlib import Path

from todo_store import add_task, list_tasks, set_done


class TodoStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db=str(Path(self.temp.name)/'tasks.sqlite3')

    def test_add_trims_and_lists_in_id_order(self):
        first=add_task(self.db,'  First  ')
        second=add_task(self.db,'Second')
        self.assertLess(first,second)
        self.assertEqual(list_tasks(self.db),[
            {'id':first,'title':'First','done':False},
            {'id':second,'title':'Second','done':False}])

    def test_blank_title_is_rejected(self):
        with self.assertRaises(ValueError):add_task(self.db,' \t ')

    def test_completion_is_persisted_and_missing_id_is_false(self):
        task_id=add_task(self.db,'Persist me')
        self.assertTrue(set_done(self.db,task_id))
        self.assertEqual(list_tasks(self.db)[0]['done'],True)
        self.assertFalse(set_done(self.db,999))


if __name__=='__main__':unittest.main()
