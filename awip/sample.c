#include <stdio.h>

typedef struct {
    int id;
    int score;
} Student;

int calculateGrade(int score) {
    if (score >= 85) {
        return 1;
    } else if (score >= 70) {
        return 2;
    } else {
        return 3;
    }
}

void printStudentInfo(Student s) {
    printf("ID: %d\n", s.id);
    printf("Score: %d\n", s.score);

    int grade = calculateGrade(s.score);
    if (grade == 1) {
        printf("Grade: High\n");
    } else if (grade == 2) {
        printf("Grade: Medium\n");
    } else {
        printf("Grade: Low\n");
    }
}

int main() {
    Student classList[3] = {{101, 92}, {102, 76}, {103, 65}};
    int i = 0;

    while (i < 3) {
        printStudentInfo(classList[i]);
        i++;
    }

    for (int j = 0; j < 3; j++) {
        if (classList[j].score < 70) {
            printf("Student %d needs improvement.\n", classList[j].id);
        }
    }

    return 0;
}
